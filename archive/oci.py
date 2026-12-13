# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""OCI image layouts with one OCI layer per snapshot store."""

import datetime
import hashlib
import json
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TypedDict

import util

import tar
import uapi16

_WHITEOUT = ".wh."
_LAYER_MEDIA_TYPES = {
    "none": "application/vnd.oci.image.layer.v1.tar",
    "zstd": "application/vnd.oci.image.layer.v1.tar+zstd",
}


class Config(TypedDict):
    architecture: str
    image_id: str
    version: str
    labels: dict[str, str]
    annotations: dict[str, str]


def _parent(name: str) -> str:
    return name.rpartition("/")[0]


def layer_objects(
    previous: Sequence[uapi16.Object], current: Sequence[uapi16.Object], epoch: int
) -> list[uapi16.Object]:
    """Return the tar entries that turn the tree in `previous` into the tree in `current`."""
    # A tar hardlink entry must refer to an entry earlier in the same archive. compare() reports every
    # name of a changed hardlink group, so the layer contains the whole group.
    changed, removed = uapi16.compare(previous[1:], current[1:])
    after = uapi16.by_name(current[1:])

    whiteouts: dict[str, uapi16.Object] = {}
    for name in removed:
        parent = _parent(name)
        # Removing a directory also removes its contents, so a name below it needs no whiteout.
        if parent and after.get(parent, {}).get("type") != "dir":
            continue
        whiteout = f"{parent}/{_WHITEOUT}" if parent else _WHITEOUT
        whiteout += name.rpartition("/")[2]
        whiteouts[whiteout] = {
            "name": whiteout,
            "type": "reg",
            "mode": 0o644,
            "size": 0,
            "mTimeNSec": epoch * 10**9,
        }

    for name in changed:
        if name.rpartition("/")[2].startswith(_WHITEOUT):
            util.fail(f"oci: {name!r} starts with {_WHITEOUT!r}, which an OCI layer reads as a whiteout")

    # Runtimes create a missing parent directory with default metadata. Every entry therefore comes
    # with its parent directories.
    names = set(changed)
    for name in [*changed, *whiteouts]:
        while name := _parent(name):
            names.add(name)

    entries = [after[name] for name in names if name in after] + list(whiteouts.values())
    return [current[0], *sorted(entries, key=lambda obj: uapi16.order(obj["name"]))]


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def _blob(blobs: Path, source: Path) -> tuple[str, int]:
    digest = _digest(source)
    size = source.stat().st_size
    destination = blobs / digest.removeprefix("sha256:")
    if destination.exists():
        source.unlink()
    else:
        shutil.move(source, destination)
        destination.chmod(0o644)
    return digest, size


def _json_blob(blobs: Path, value: dict[str, Any], media_type: str) -> dict[str, Any]:
    data = json.dumps(value).encode()
    digest = hashlib.sha256(data).hexdigest()
    (blobs / digest).write_bytes(data)
    (blobs / digest).chmod(0o644)
    return {"mediaType": media_type, "digest": f"sha256:{digest}", "size": len(data)}


def pack(snapshot: uapi16.Snapshot, out: Path, epoch: int, compression: str, config: Config) -> None:
    """Write the OCI image layout of `snapshot` to the directory `out`, one layer per store."""
    if compression not in _LAYER_MEDIA_TYPES:
        util.fail(f"oci: unknown compression {compression!r}")
    blobs = out / "blobs/sha256"
    blobs.mkdir(parents=True)
    layers: list[dict[str, Any]] = []
    diff_ids: list[str] = []
    # In an action, /var/tmp is the scratch directory of Buck. It is on the same filesystem as `out`, so
    # moving a layer into `out` copies no data.
    with tempfile.TemporaryDirectory(dir="/var/tmp") as scratch:
        empty = Path(scratch) / "empty"
        empty.touch()
        # The OCI image spec expects at least one layer. An image without stores therefore gets one OCI
        # layer that contains only the root directory.
        listings = [uapi16.read(store / uapi16.MANIFEST) for store in snapshot.stores] or [snapshot.objects]
        previous: list[uapi16.Object] = []
        for index, listing in enumerate(listings):
            # tar has no socket type, so no layer contains sockets.
            current = [obj for obj in listing if obj.get("type") != "sock"]
            raw = Path(scratch) / f"layer-{index}.tar"
            tar.pack_manifest(
                layer_objects(previous, current, epoch),
                # Only whiteouts are regular files without a digest.
                lambda obj: snapshot.content(obj) if "sha256" in obj else empty,
                raw,
                align=compression == "none",
            )
            diff_ids.append(_digest(raw))
            if compression == "zstd":
                packed = raw.with_suffix(".tar.zst")
                util.compress_zstd(raw, packed)
                raw.unlink()
            else:
                packed = raw
            digest, size = _blob(blobs, packed)
            layers.append({"mediaType": _LAYER_MEDIA_TYPES[compression], "digest": digest, "size": size})
            previous = current

    created = datetime.datetime.fromtimestamp(epoch, tz=datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    image_config = {
        "created": created,
        "architecture": config["architecture"],
        "os": "linux",
        "rootfs": {"type": "layers", "diff_ids": diff_ids},
        "config": {
            "Cmd": ["/sbin/init"],
            **({"Labels": config["labels"]} if config["labels"] else {}),
        },
        "history": [{"created": created, "created_by": "tine"} for _ in layers],
    }
    manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": _json_blob(blobs, image_config, "application/vnd.oci.image.config.v1+json"),
        "layers": layers,
        "annotations": {"org.opencontainers.image.version": config["version"], **config["annotations"]},
    }
    descriptor = _json_blob(blobs, manifest, "application/vnd.oci.image.manifest.v1+json")
    descriptor["platform"] = {"architecture": config["architecture"], "os": "linux"}
    descriptor["annotations"] = {"org.opencontainers.image.ref.name": config["image_id"]}
    index = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [descriptor],
    }
    (out / "index.json").write_text(json.dumps(index))
    (out / "oci-layout").write_text(json.dumps({"imageLayoutVersion": "1.0.0"}))
