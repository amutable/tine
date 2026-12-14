# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Check the OCI image layout of `:chained-oci`.

The child layer of the image adds /etc/tine/from-child and removes /etc/tine/from-base-gone. The OCI
layer of the child must contain the added file and a whiteout for the removed file, and no copy of
/etc/tine/from-base-kept, which the child keeps from its parent. The top OCI layer contains only the
os-release with the image identity. umoci unpacks the layout, and the tree it unpacks must match the
UAPI.16 manifest of the image.
"""

import base64
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

_TYPES = {stat.S_IFREG: "reg", stat.S_IFDIR: "dir", stat.S_IFLNK: "lnk"}


def blob(layout: Path, descriptor: dict) -> bytes:
    data = (layout / "blobs/sha256" / descriptor["digest"].removeprefix("sha256:")).read_bytes()
    assert "sha256:" + hashlib.sha256(data).hexdigest() == descriptor["digest"], descriptor
    assert len(data) == descriptor["size"], descriptor
    return data


def layer_names(layout: Path, descriptor: dict, diff_id: str) -> set[str]:
    data = blob(layout, descriptor)
    if descriptor["mediaType"].endswith("+zstd"):
        data = subprocess.run(["zstd", "-dc"], input=data, capture_output=True, check=True).stdout
    assert "sha256:" + hashlib.sha256(data).hexdigest() == diff_id
    with tarfile.open(fileobj=io.BytesIO(data)) as layer:
        return set(layer.getnames())


def expected_tree(manifest: Path) -> tuple[dict[str, tuple], list[set[str]]]:
    """Return what umoci must unpack for each name in `manifest`, and the hardlink groups."""
    records = [json.loads(record) for record in manifest.read_bytes().split(b"\x1e")[2:-1]]
    tree: dict[str, tuple] = {}
    groups: dict[int, set[str]] = {}
    for obj in records:
        # tar has no socket type, so no OCI layer contains sockets.
        if obj["type"] == "sock":
            continue
        if obj["type"] == "lnk":
            tree[obj["name"]] = ("lnk", base64.b64decode(obj["contents"][0]["literal"]))
        else:
            tree[obj["name"]] = (obj["type"], obj["mode"], obj.get("sha256"))
        if "inodeToken" in obj:
            groups.setdefault(obj["inodeToken"], set()).add(obj["name"])
    return tree, list(groups.values())


def unpacked_tree(rootfs: Path) -> tuple[dict[str, tuple], dict[int, set[str]]]:
    tree: dict[str, tuple] = {}
    inodes: dict[int, set[str]] = {}
    for path in sorted(rootfs.rglob("*")):
        name = path.relative_to(rootfs).as_posix()
        st = path.lstat()
        kind = _TYPES.get(stat.S_IFMT(st.st_mode), "other")
        if kind == "lnk":
            tree[name] = ("lnk", os.fsencode(path.readlink()))
            continue
        digest = None
        if kind == "reg":
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            inodes.setdefault(st.st_ino, set()).add(name)
        tree[name] = (kind, stat.S_IMODE(st.st_mode), digest)
    return tree, inodes


def check_umoci(layout: Path, manifest: Path) -> None:
    with tempfile.TemporaryDirectory() as scratch:
        bundle = Path(scratch) / "bundle"
        subprocess.run(
            ["umoci", "unpack", "--rootless", "--image", f"{layout}:chained-oci", bundle], check=True
        )
        actual, inodes = unpacked_tree(bundle / "rootfs")
        os_release = (bundle / "rootfs/usr/lib/os-release").read_text()
        assert 'IMAGE_ID="chained-oci"' in os_release.splitlines(), os_release
        expected, groups = expected_tree(manifest)

    missing = expected.keys() - actual.keys()
    extra = actual.keys() - expected.keys()
    assert not missing and not extra, f"missing {sorted(missing)}, extra {sorted(extra)}"
    different = {name: (expected[name], actual[name]) for name in expected if expected[name] != actual[name]}
    assert not different, different
    for group in groups:
        assert group in inodes.values(), f"umoci did not unpack {sorted(group)} as one inode"


def main() -> None:
    layout = Path(sys.argv[1])
    check_umoci(layout, Path(sys.argv[2]))
    assert json.loads((layout / "oci-layout").read_text()) == {"imageLayoutVersion": "1.0.0"}
    (descriptor,) = json.loads((layout / "index.json").read_text())["manifests"]
    manifest = json.loads(blob(layout, descriptor))
    config = json.loads(blob(layout, manifest["config"]))
    layers = manifest["layers"]
    assert len(layers) >= 2, layers
    assert len(config["rootfs"]["diff_ids"]) == len(layers), config
    assert config["config"]["Labels"] == {"org.example.layers": "chained"}, config

    names = layer_names(layout, layers[-2], config["rootfs"]["diff_ids"][-2])
    assert "./etc/tine/from-child" in names, sorted(names)
    assert "./etc/tine/.wh.from-base-gone" in names, sorted(names)
    assert "./etc/tine/from-base-kept" not in names, sorted(names)
    names = layer_names(layout, layers[-1], config["rootfs"]["diff_ids"][-1])
    assert names == {".", "./usr", "./usr/lib", "./usr/lib/os-release"}, sorted(names)


if __name__ == "__main__":
    main()
