# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for the files the Go module fetch stages, and for the module cache it leaves.

buck test tine//go:test
"""

import tempfile
import unittest
from pathlib import Path
from typing import override

import fetch


class TestStage(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.scratch = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="go-fetch-test.", dir="/var/tmp"))
        )
        self.tree = self.scratch / "tree"

    def _spec(self, mod: str, *modules: str, pins: str) -> fetch.Spec:
        for path in [*modules, pins]:
            written = self.scratch / "src" / path
            written.parent.mkdir(parents=True, exist_ok=True)
            written.write_text(path, encoding="utf-8")
        return {
            "mod": mod,
            "module_cache_dir": str(self.scratch / "cache"),
            "modules": {path: str(self.scratch / "src" / path) for path in modules},
            "sum": str(self.scratch / "src" / pins),
            "toolchain": None,
        }

    def _staged(self) -> dict[str, str]:
        return {
            str(path.relative_to(self.tree)): path.read_text(encoding="utf-8")
            for path in self.tree.rglob("*")
            if path.is_file()
        }

    def test_replacements_keep_their_place_beside_the_module(self) -> None:
        spec = self._spec("server/go.mod", "server/go.mod", "api/go.mod", pins="server/go.sum")

        self.assertEqual(fetch.stage(spec, self.tree), self.tree / "server")
        self.assertEqual(
            self._staged(),
            {"api/go.mod": "api/go.mod", "server/go.mod": "server/go.mod", "server/go.sum": "server/go.sum"},
        )

    def test_a_module_at_the_root_of_the_source(self) -> None:
        spec = self._spec("go.mod", "go.mod", "internal/api/go.mod", pins="go.sum")

        self.assertEqual(fetch.stage(spec, self.tree), self.tree)
        self.assertEqual(
            self._staged(),
            {"go.mod": "go.mod", "go.sum": "go.sum", "internal/api/go.mod": "internal/api/go.mod"},
        )


class TestNormalize(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.cache = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="go-fetch-test.", dir="/var/tmp"))
        )
        self.versions = self.cache / "cache/download/github.com/!burnt!sushi/toml/@v"
        self.versions.mkdir(parents=True)

    def test_an_info_file_contains_only_its_version(self) -> None:
        # go stores a `.info` file as the source served it, with fields that differ between sources. Write
        # `.info` files with a commit time and a VCS origin, one of them for an escaped version with
        # uppercase letters, and check that only the unescaped version is left. `.mod` files stay as they
        # are.
        served = '{"Version":"v1.3.2","Time":"2023-06-08T06:13:44Z","Origin":{"VCS":"git"}}'
        (self.versions / "v1.3.2.info").write_text(served, encoding="utf-8")
        (self.versions / "v1.4.0-!r!c1.info").write_text('{"Version":"v1.4.0-RC1"}\n', encoding="utf-8")
        (self.versions / "v1.3.2.mod").write_text(served, encoding="utf-8")

        fetch.normalize(self.cache)

        self.assertEqual((self.versions / "v1.3.2.info").read_text(encoding="utf-8"), '{"Version":"v1.3.2"}')
        self.assertEqual(
            (self.versions / "v1.4.0-!r!c1.info").read_text(encoding="utf-8"), '{"Version":"v1.4.0-RC1"}'
        )
        self.assertEqual((self.versions / "v1.3.2.mod").read_text(encoding="utf-8"), served)

    def test_repository_clones_and_checksum_tiles_are_removed(self) -> None:
        # A module that go fetches from its repository leaves a clone below `cache/vcs`, and a lookup in
        # the checksum database leaves tiles below `cache/download/sumdb`. Create both, and check that
        # they are gone while the module files stay.
        clone = self.cache / "cache/vcs/0123abcd"
        clone.mkdir(parents=True)
        (clone / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        tile = self.cache / "cache/download/sumdb/sum.golang.org/tile/8/0/000"
        tile.parent.mkdir(parents=True)
        tile.write_bytes(b"a tile")
        (self.versions / "v1.3.2.mod").write_text("module github.com/BurntSushi/toml\n", encoding="utf-8")

        fetch.normalize(self.cache)

        self.assertFalse((self.cache / "cache/vcs").exists())
        self.assertFalse((self.cache / "cache/download/sumdb").exists())
        self.assertTrue((self.versions / "v1.3.2.mod").is_file())
