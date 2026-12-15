# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for the checkout of a source checkout's pinned packaging.

buck test tine//package:packaging-test
"""

import contextlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import override
from unittest import mock

import packaging


def git(directory: Path, *args: str) -> str:
    command = ["git", "-C", str(directory), "-c", "user.name=Test", "-c", "user.email=test@example.com"]
    return subprocess.run([*command, *args], check=True, stdout=subprocess.PIPE, text=True).stdout.strip()


class CheckOut(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.scratch = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="packaging-test.", dir="/var/tmp"))
        )
        self.enterContext(
            mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull})
        )
        self.upstream = self.scratch / "rpms" / "hello"
        self.upstream.mkdir(parents=True)
        git(self.upstream, "init", "--quiet", "--initial-branch=rawhide")
        # Forges serve filtered fetches. Without uploadpack.allowFilter, git ignores the filter of the
        # fetch for a pin with a `path`, and git read-tree fetches no missing files.
        git(self.upstream, "config", "uploadpack.allowFilter", "true")
        (self.upstream / "hello.spec").write_text("Name: hello\n")
        (self.upstream / "fix.patch").write_text("first\n")
        git(self.upstream, "add", ".")
        git(self.upstream, "commit", "--quiet", "--message", "first")
        self.first = git(self.upstream, "rev-parse", "HEAD")
        (self.upstream / "fix.patch").write_text("second\n")
        git(self.upstream, "commit", "--quiet", "--all", "--message", "second")
        git(self.upstream, "switch", "--quiet", "--create", "f42", self.first)
        (self.upstream / "other.patch").write_text("branch\n")
        git(self.upstream, "add", ".")
        git(self.upstream, "commit", "--quiet", "--message", "f42")
        self.other = git(self.upstream, "rev-parse", "HEAD")
        self.out = self.scratch / "packaging"

    def check_out(self, pin: object) -> None:
        self.check_out_pins({"fedora": pin, "centos": self.pin(self.other) | {"ref": "refs/heads/c10s"}})

    def check_out_pins(self, pins: object) -> None:
        path = self.scratch / "checkout" / "packaging.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(pins))
        packaging.check_out(path, "fedora", self.out)

    def pin(self, commit: str) -> dict[str, str]:
        return {"repository": self.upstream.as_uri(), "ref": "refs/heads/rawhide", "commit": commit}

    def test_the_pinned_commit_is_checked_out_without_its_repository(self) -> None:
        self.check_out(self.pin(self.first))
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["fix.patch", "hello.spec"])
        self.assertEqual((self.out / "fix.patch").read_text(), "first\n")

    def test_a_commit_must_be_spelled_out_in_full(self) -> None:
        for commit in (self.first[:12], self.first.upper(), "main"):
            with self.subTest(commit=commit), self.assertRaisesRegex(SystemExit, "40 lowercase hex digits"):
                self.check_out(self.pin(commit))

    def test_a_malformed_pin_names_its_file(self) -> None:
        for pin in (
            [],
            {"repository": self.upstream.as_uri(), "commit": self.first},
            self.pin(self.first) | {"ref": ""},
            self.pin(self.first) | {"branch": "rawhide"},
        ):
            with (
                self.subTest(pin=pin),
                self.assertRaisesRegex(SystemExit, "packaging.json: the packaging pin of fedora must"),
            ):
                self.check_out(pin)

    def test_a_pin_file_must_map_distros_to_pins(self) -> None:
        with self.assertRaisesRegex(SystemExit, "packaging.json: the packaging pin must be a JSON object"):
            self.check_out_pins([self.pin(self.first)])

    def test_a_pin_file_without_the_distro_fails(self) -> None:
        with self.assertRaisesRegex(SystemExit, "packaging.json: the packaging pin has no entry for fedora"):
            self.check_out_pins({"centos": self.pin(self.first)})

    def test_the_commit_must_be_on_the_ref(self) -> None:
        with self.assertRaisesRegex(SystemExit, f"commit {self.other} is not on refs/heads/rawhide"):
            self.check_out(self.pin(self.other))

    def test_a_relative_repository_is_in_the_working_directory(self) -> None:
        with contextlib.chdir(self.scratch):
            self.check_out(self.pin(self.first) | {"repository": "rpms/hello"})
        self.assertEqual((self.out / "fix.patch").read_text(), "first\n")

    def test_a_symlink_at_the_top_of_the_tree_fails(self) -> None:
        git(self.upstream, "switch", "--quiet", "rawhide")
        (self.upstream / "escape.patch").symlink_to("/etc/os-release")
        git(self.upstream, "add", ".")
        git(self.upstream, "commit", "--quiet", "--message", "symlink")
        with self.assertRaisesRegex(SystemExit, "contains symlinks at the top of its tree: escape.patch"):
            self.check_out(self.pin(git(self.upstream, "rev-parse", "HEAD")))

    def commit_directory(self, directory: str) -> str:
        """Commit a file `rules` in `directory` on rawhide; the hash of the commit."""
        git(self.upstream, "switch", "--quiet", "rawhide")
        (self.upstream / directory).mkdir(parents=True)
        (self.upstream / directory / "rules").write_text("rules\n")
        git(self.upstream, "add", ".")
        git(self.upstream, "commit", "--quiet", "--message", directory)
        return git(self.upstream, "rev-parse", "HEAD")

    def test_the_path_of_a_pin_is_checked_out_alone(self) -> None:
        # A repository can contain the packaging of many packages, each in its own directory. Check that
        # `out` contains the files of the directory that the `path` of a pin names, and nothing else of
        # the commit. git read-tree fetches the files of `path` from inside `out`. The repository is a
        # relative path without its `.git` suffix, to check that git still finds it.
        pin = self.pin(self.commit_directory("packages/hello"))
        git(self.scratch, "clone", "--quiet", "--bare", str(self.upstream), "bare.git")
        git(self.scratch / "bare.git", "config", "uploadpack.allowFilter", "true")
        with contextlib.chdir(self.scratch):
            self.check_out(pin | {"repository": "bare", "path": "packages/hello"})
        self.assertEqual([path.name for path in self.out.iterdir()], ["rules"])
        self.assertEqual((self.out / "rules").read_text(), "rules\n")

    def test_a_symlink_at_the_top_of_the_path_fails(self) -> None:
        # The symlink check of the whole tree applies to the top of `path` too. Commit a symlink in the
        # directory of a pin with a `path` and check that the checkout names it.
        self.commit_directory("packages/hello")
        (self.upstream / "packages" / "hello" / "escape.patch").symlink_to("/etc/os-release")
        git(self.upstream, "add", ".")
        git(self.upstream, "commit", "--quiet", "--message", "symlink")
        pin = self.pin(git(self.upstream, "rev-parse", "HEAD")) | {"path": "packages/hello"}
        with self.assertRaisesRegex(
            SystemExit, "contains symlinks at the top of packages/hello: escape.patch"
        ):
            self.check_out(pin)

    def test_a_missing_path_fails(self) -> None:
        # Check that a pin whose commit has no directory at `path` fails, and so does a `path` that names
        # a file of the commit.
        for path in ("debian", "fix.patch"):
            # check_out() fails when `out` exists. Buck removes `out` before each run of the action, and
            # each subtest uses an `out` of its own.
            self.out = self.scratch / f"packaging-{path}"
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(SystemExit, f"cannot check out {path} of commit {self.first}"),
            ):
                self.check_out(self.pin(self.first) | {"path": path})

    def test_the_path_of_a_pin_must_be_a_plain_relative_path(self) -> None:
        # Check that the build rejects an absolute `path` and a `path` that is empty or not a string.
        # util_test.py checks which paths are plain.
        pin = self.pin(self.first)
        with self.assertRaisesRegex(
            SystemExit, "packaging.json: the packaging pin's path .* is not a relative"
        ):
            self.check_out(pin | {"path": "/debian"})
        for path in (None, "", 5):
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(SystemExit, "packaging.json: the packaging pin of fedora must"),
            ):
                self.check_out(pin | {"path": path})

    def test_a_missing_ref_names_the_pin(self) -> None:
        with self.assertRaisesRegex(SystemExit, "packaging.json: cannot fetch refs/heads/f41"):
            self.check_out(self.pin(self.first) | {"ref": "refs/heads/f41"})


if __name__ == "__main__":
    unittest.main()
