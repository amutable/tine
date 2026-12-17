# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for reading the inventory of a materialized alpm repository.

buck test tine//package_system/pacman:test
"""

import tempfile
import unittest
from pathlib import Path

import alpm
import snapshot

SHA256 = "2092EC7A0391416E4A1757C455BC071D7B58A124CEDC83F582CB7D37D52F211B"
ENTRY = {
    "FILENAME": ["pacman-7.1.0-2-x86_64.pkg.tar.zst"],
    "NAME": ["pacman"],
    "VERSION": ["7.1.0-2"],
    "CSIZE": ["991730"],
    "SHA256SUM": [SHA256],
}


class TestPinnedInventory(unittest.TestCase):
    def test_reads_the_database_that_the_spec_names(self) -> None:
        # pinned_inventory() must read the database at the path the spec names in a materialized
        # repository and return its packages keyed by their lower-case checksum. Write a database with
        # one package and compare the result.
        spec = snapshot.Spec(
            id="core",
            baseurl="https://archive.invalid/repos/2026/12/12/core/os/x86_64",
            arch="x86_64",
            db="core.db",
        )
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            alpm.write_db([("pacman-7.1.0-2", ENTRY)], root / "core.db", 1739577600)
            packages = snapshot.pinned_inventory(spec, root)

        self.assertEqual(
            packages, {SHA256.lower(): {"location": "pacman-7.1.0-2-x86_64.pkg.tar.zst", "size": 991730}}
        )


if __name__ == "__main__":
    unittest.main()
