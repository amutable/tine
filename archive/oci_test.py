# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""OCI image layout tests."""

import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from typing import Any, override

import oci
import uapi16

EPOCH = 1000000000
ROOT: uapi16.Object = {
    "mediaType": uapi16.MEDIA_TYPE,
    "type": "dir",
    "mode": 0o755,
    "uid": 0,
    "gid": 0,
    "mTimeNSec": 0,
}
CONFIG = oci.Config(
    architecture="amd64",
    image_id="demo",
    version="1.2",
    labels={"label": "value"},
    annotations={"note": "text"},
)


def _dir(name: str, mtime: int = 0) -> uapi16.Object:
    return {"name": name, "type": "dir", "mode": 0o755, "uid": 0, "gid": 0, "mTimeNSec": mtime}


def _file(name: str, data: bytes, token: int | None = None) -> uapi16.Object:
    obj: uapi16.Object = {
        "name": name,
        "type": "reg",
        "mode": 0o644,
        "uid": 0,
        "gid": 0,
        "mTimeNSec": 0,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    if token:
        obj["inodeToken"] = token
    return obj


def _names(objects: list[uapi16.Object]) -> list[str]:
    return [obj.get("name", ".") for obj in objects]


class TestLayerObjects(unittest.TestCase):
    def test_first_layer_contains_everything(self) -> None:
        # Without a previous layer, the layer contains the whole tree in manifest order.
        current = [ROOT, _dir("etc"), _file("etc/os-release", b"x")]
        self.assertEqual(_names(oci.layer_objects([], current, EPOCH)), [".", "etc", "etc/os-release"])

    def test_unchanged_entries_are_left_out(self) -> None:
        # A file that changed goes into the layer together with its parent directories, and an
        # unchanged sibling stays out of it.
        previous = [ROOT, _dir("usr"), _dir("usr/lib"), _file("usr/lib/a", b"a"), _file("usr/lib/b", b"b")]
        current = [ROOT, _dir("usr"), _dir("usr/lib"), _file("usr/lib/a", b"a"), _file("usr/lib/b", b"new")]
        self.assertEqual(
            _names(oci.layer_objects(previous, current, EPOCH)), [".", "usr", "usr/lib", "usr/lib/b"]
        )

    def test_removed_entries_become_whiteouts(self) -> None:
        # A removed file becomes a whiteout in its parent. A removed directory becomes a single
        # whiteout. Its contents need no whiteouts of their own, because removing the directory
        # removes them too.
        previous = [
            ROOT,
            _dir("etc"),
            _file("etc/gone", b"x"),
            _dir("old"),
            _file("old/file", b"y"),
            _file("kept", b"z"),
        ]
        current = [ROOT, _dir("etc"), _file("kept", b"z")]
        objects = oci.layer_objects(previous, current, EPOCH)
        self.assertEqual(_names(objects), [".", ".wh.old", "etc", "etc/.wh.gone"])
        whiteout = objects[1]
        self.assertEqual((whiteout["type"], whiteout["size"]), ("reg", 0))
        self.assertNotIn("sha256", whiteout)

    def test_changed_hardlink_group_goes_in_whole(self) -> None:
        # Adding a link to an existing file changes its hardlink group. A tar hardlink refers to an
        # entry earlier in the same archive, so the layer must contain the old name of the inode too.
        # The tokens differ between the manifests, which must not count as a change by itself.
        previous = [ROOT, _file("a", b"a", token=7), _file("b", b"b"), _file("c", b"c", token=7)]
        current = [
            ROOT,
            _file("a", b"a", token=1),
            _file("b", b"b"),
            _file("c", b"c", token=1),
            _file("d", b"a", token=1),
        ]
        self.assertEqual(_names(oci.layer_objects(previous, current, EPOCH)), [".", "a", "c", "d"])
        renumbered = [ROOT, _file("a", b"a", token=3), _file("b", b"b"), _file("c", b"c", token=3)]
        self.assertEqual(_names(oci.layer_objects(previous, renumbered, EPOCH)), ["."])

    def test_whiteout_names_are_rejected(self) -> None:
        # An OCI layer reads a file named `.wh.<name>` as a whiteout, so a file of the image with such a
        # name cannot go into a layer.
        with self.assertRaises(SystemExit):
            oci.layer_objects([], [ROOT, _file(".wh.literal", b"x")], EPOCH)


class TestPack(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/var/tmp")))

    def _store(self, name: str, objects: list[uapi16.Object], blobs: list[bytes]) -> Path:
        store = self.scratch / name
        (store / "blobs").mkdir(parents=True)
        for data in blobs:
            (store / "blobs" / hashlib.sha256(data).hexdigest()).write_bytes(data)
        uapi16.write_objects([ROOT, *objects], store / uapi16.MANIFEST)
        return store

    def _blob(self, out: Path, descriptor: dict[str, object]) -> bytes:
        digest = descriptor["digest"]
        assert isinstance(digest, str)
        data = (out / "blobs/sha256" / digest.removeprefix("sha256:")).read_bytes()
        self.assertEqual(len(data), descriptor["size"])
        self.assertEqual("sha256:" + hashlib.sha256(data).hexdigest(), digest)
        return data

    def test_one_oci_layer_per_store(self) -> None:
        # Two stores, where the second adds a file and removes one, produce a layout with two layers.
        # The second layer contains only the added file and a whiteout for the removed one. The
        # configuration and the manifest contain the architecture, labels, annotations and version.
        base = self._store("base", [_file("a", b"a"), _file("b", b"b")], [b"a", b"b"])
        top = self._store("top", [_file("a", b"a"), _file("c", b"c")], [b"c"])
        out = self.scratch / "image.oci"
        oci.pack(uapi16.Snapshot([base, top]), out, EPOCH, "none", CONFIG)

        self.assertEqual(json.loads((out / "oci-layout").read_text()), {"imageLayoutVersion": "1.0.0"})
        index = json.loads((out / "index.json").read_text())
        (descriptor,) = index["manifests"]
        self.assertEqual(descriptor["platform"], {"architecture": "amd64", "os": "linux"})
        manifest = json.loads(self._blob(out, descriptor))
        self.assertEqual(
            manifest["annotations"], {"org.opencontainers.image.version": "1.2", "note": "text"}
        )
        config = json.loads(self._blob(out, manifest["config"]))
        self.assertEqual(config["architecture"], "amd64")
        self.assertEqual(config["config"]["Labels"], {"label": "value"})
        self.assertEqual(config["created"], "2001-09-09T01:46:40Z")

        # Without compression a layer's digest is its diff ID.
        self.assertEqual(len(manifest["layers"]), 2)
        self.assertEqual(config["rootfs"]["diff_ids"], [layer["digest"] for layer in manifest["layers"]])
        self.assertEqual(len(config["history"]), 2)
        members: list[list[str]] = []
        for layer in manifest["layers"]:
            self.assertEqual(layer["mediaType"], "application/vnd.oci.image.layer.v1.tar")
            with tarfile.open(fileobj=io.BytesIO(self._blob(out, layer))) as packed:
                members.append(sorted(packed.getnames()))
        self.assertEqual(members, [[".", "./a", "./b"], [".", "./.wh.b", "./c"]])

    def _manifest(self, out: Path) -> dict[str, Any]:
        (descriptor,) = json.loads((out / "index.json").read_text())["manifests"]
        return json.loads(self._blob(out, descriptor))

    def test_images_with_a_common_parent_share_its_layers(self) -> None:
        # Two images that share the stores of a parent must have identical lower OCI layers, so that a
        # registry or runtime that has the parent's layers reuses them. Pack the parent stores alone and
        # with a store on top, with and without compression, and compare the layer digests.
        base = self._store(
            "base", [_file("a", b"a"), _file("b", b"b", token=1), _file("c", b"b", token=1)], [b"a", b"b"]
        )
        middle = self._store("middle", [_file("a", b"new"), _file("b", b"b")], [b"new"])
        top = self._store("top", [_file("a", b"new")], [])
        for compression in ("none", "zstd"):
            parent, child = self.scratch / f"parent-{compression}", self.scratch / f"child-{compression}"
            oci.pack(uapi16.Snapshot([base, middle]), parent, EPOCH, compression, CONFIG)
            oci.pack(uapi16.Snapshot([base, middle, top]), child, EPOCH, compression, CONFIG)
            parent_layers = self._manifest(parent)["layers"]
            child_layers = self._manifest(child)["layers"]
            self.assertEqual(len(child_layers), 3)
            self.assertEqual(child_layers[:2], parent_layers)

    def test_image_without_layers(self) -> None:
        # An image without stores still gets one OCI layer, because the OCI image spec expects at least
        # one. The layer contains only the root directory.
        out = self.scratch / "image.oci"
        oci.pack(uapi16.Snapshot([]), out, EPOCH, "none", CONFIG)
        (layer,) = self._manifest(out)["layers"]
        with tarfile.open(fileobj=io.BytesIO(self._blob(out, layer))) as packed:
            self.assertEqual(packed.getnames(), ["."])

    def test_image_id_names_the_manifest(self) -> None:
        # The index entry of the manifest must contain the image ID as org.opencontainers.image.ref.name.
        out = self.scratch / "image.oci"
        oci.pack(uapi16.Snapshot([]), out, EPOCH, "none", CONFIG)
        (descriptor,) = json.loads((out / "index.json").read_text())["manifests"]
        self.assertEqual(descriptor["annotations"], {"org.opencontainers.image.ref.name": "demo"})


if __name__ == "__main__":
    unittest.main()
