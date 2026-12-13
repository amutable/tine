# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Check the OCI image layout of `:chained-oci`.

The child layer of the image adds /etc/tine/from-child and removes /etc/tine/from-base-gone. The top OCI
layer must contain the added file and a whiteout for the removed file, and no copy of
/etc/tine/from-base-kept, which the child keeps from its parent.
"""

import hashlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path


def blob(layout: Path, descriptor: dict) -> bytes:
    data = (layout / "blobs/sha256" / descriptor["digest"].removeprefix("sha256:")).read_bytes()
    assert "sha256:" + hashlib.sha256(data).hexdigest() == descriptor["digest"], descriptor
    assert len(data) == descriptor["size"], descriptor
    return data


def main() -> None:
    layout = Path(sys.argv[1])
    assert json.loads((layout / "oci-layout").read_text()) == {"imageLayoutVersion": "1.0.0"}
    (descriptor,) = json.loads((layout / "index.json").read_text())["manifests"]
    manifest = json.loads(blob(layout, descriptor))
    config = json.loads(blob(layout, manifest["config"]))
    layers = manifest["layers"]
    assert len(layers) >= 2, layers
    assert len(config["rootfs"]["diff_ids"]) == len(layers), config
    assert config["config"]["Labels"] == {"org.example.layers": "chained"}, config

    data = blob(layout, layers[-1])
    if layers[-1]["mediaType"].endswith("+zstd"):
        data = subprocess.run(["zstd", "-dc"], input=data, capture_output=True, check=True).stdout
    assert "sha256:" + hashlib.sha256(data).hexdigest() == config["rootfs"]["diff_ids"][-1]
    with tarfile.open(fileobj=io.BytesIO(data)) as top:
        names = set(top.getnames())
    assert "./etc/tine/from-child" in names, sorted(names)
    assert "./etc/tine/.wh.from-base-gone" in names, sorted(names)
    assert "./etc/tine/from-base-kept" not in names, sorted(names)


if __name__ == "__main__":
    main()
