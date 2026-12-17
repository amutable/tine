# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for reading the inventory of a materialized RPM repository.

buck test tine//package_system/rpm:snapshot-test
"""

import gzip
import tempfile
import unittest
from pathlib import Path

import snapshot
import snapshotter

PKGID = "03571d298ed24c615641d54dec4eb023ef5710a2b8cb9304acb66e372cab9c46"
SPEC = snapshotter.Spec(id="fedora", baseurl="https://mirror.invalid/fedora", arch="x86_64")


def repomd(href: str) -> str:
    return f"""<?xml version='1.0' encoding='utf-8'?>
<repomd xmlns="http://linux.duke.edu/metadata/repo">
  <data type="filelists"><location href="repodata/filelists.xml.gz"/></data>
  <data type="primary"><location href="{href}"/></data>
</repomd>
"""


PRIMARY = f"""<?xml version="1.0" encoding="UTF-8"?>
<metadata xmlns="http://linux.duke.edu/metadata/common" packages="1">
  <package type="rpm">
    <checksum type="sha256" pkgid="YES">{PKGID}</checksum>
    <location href="Packages/b/bash-5.3.0-1.fc46.x86_64.rpm"/>
    <size package="1934127"/>
  </package>
</metadata>
"""


class TestPinnedInventory(unittest.TestCase):
    def test_reads_the_primary_stream_that_repomd_names(self) -> None:
        # pinned_inventory() must look up the primary stream in the inline repomd.xml of a
        # materialized repository, read it from repodata/ under its own name, decompress it and
        # return the packages it describes. A second stream sits beside it to make sure the lookup
        # picks the primary one.
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / "repodata").mkdir()
            (root / "repodata/repomd.xml").write_text(repomd("repodata/1234-primary.xml.gz"))
            (root / "repodata/1234-primary.xml.gz").write_bytes(gzip.compress(PRIMARY.encode()))
            (root / "repodata/filelists.xml.gz").write_bytes(b"")
            packages = snapshot.pinned_inventory(SPEC, root)

        self.assertEqual(
            packages, {PKGID: {"location": "Packages/b/bash-5.3.0-1.fc46.x86_64.rpm", "size": 1934127}}
        )

    def test_fails_without_a_primary_stream(self) -> None:
        # A repomd.xml that names no primary stream must fail rather than yield an empty inventory.
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / "repodata").mkdir()
            (root / "repodata/repomd.xml").write_text(
                repomd("repodata/1234-primary.xml.gz").replace("primary", "other")
            )
            with self.assertRaises(SystemExit):
                snapshot.pinned_inventory(SPEC, root)


if __name__ == "__main__":
    unittest.main()
