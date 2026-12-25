# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for the pin updater

    buck test tine//bin:test

The GitHub API, the release index and the downloads are stubbed, so every kind of pin is tested offline.
"""

import contextlib
import email.message
import http.client
import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast, override
from unittest import mock

import update


def everything(path: Path) -> list[str]:
    """Return the name of every pin in the tine.pins.json at `path`."""
    return list(json.loads(path.read_text()))


def git(repository: Path, *args: str) -> str:
    """Output of a git command in `repository`, with an identity so committing works anywhere.

    Only stdout: what git says when a fixture command fails belongs on the console.
    """
    command = ["git", "-C", str(repository), "-c", "user.name=t", "-c", "user.email=t@e.st", *args]
    run = subprocess.run(command, check=True, stdout=subprocess.PIPE, encoding="utf-8")
    return run.stdout.strip()


class GitPin(unittest.TestCase):
    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repository = self.root / "origin"
        git(self.root, "init", "--quiet", "--initial-branch=main", str(self.repository))
        # Forges serve filtered fetches. Without uploadpack.allowFilter, git ignores the filter of the
        # fetch for a pin with a `path`.
        git(self.repository, "config", "uploadpack.allowFilter", "true")
        self.head = self.commit()

    def commit(self) -> str:
        """One more commit on the repository's only branch; its hash."""
        git(self.repository, "commit", "--quiet", "--allow-empty", "--message=a change")
        return git(self.repository, "rev-parse", "HEAD")

    def pin(self, ref: str = "main", commit: str = "0" * 40) -> dict[str, str]:
        return {"repository": str(self.repository), "ref": ref, "commit": commit}

    def test_takes_the_commit_the_ref_points_at(self) -> None:
        pin = self.pin()
        self.assertEqual(update._update_ref("hello", pin), ("0" * 40, self.head))
        self.assertEqual(pin["commit"], self.head)

    def test_leaves_a_pin_that_has_not_moved(self) -> None:
        pin = self.pin(commit=self.head)
        self.assertIsNone(update._update_ref("hello", pin))
        self.assertEqual(pin["commit"], self.head)

    def test_follows_the_ref_rather_than_the_default_branch(self) -> None:
        git(self.repository, "branch", "release")
        moved = self.commit()
        release, main = self.pin(ref="release"), self.pin()
        update._update_ref("hello", release)
        update._update_ref("hello", main)
        self.assertEqual((release["commit"], main["commit"]), (self.head, moved))

    def test_rejects_a_ref_that_matches_twice(self) -> None:
        git(self.repository, "tag", "main")
        with self.assertRaisesRegex(ValueError, "main matches 2 refs"):
            update._update_ref("hello", self.pin())

    def test_fails_on_a_ref_that_is_gone(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError):
            update._update_ref("hello", self.pin(ref="never-existed"))

    def test_ignores_the_configuration_of_the_checkout_it_runs_in(self) -> None:
        """A pin resolves through the credentials that clone it, not the current checkout's.

        On a runner those differ: actions/checkout persists one in the local configuration that
        reaches the repository being updated and nothing else. Stand in for it with a local rewrite
        sending the fixture somewhere there is no repository at all. A pin with `path` also fetches
        the ref, so check one of those too.
        """
        changed = self.commit_file("debian/rules")
        enclosing = self.root / "enclosing"
        git(self.root, "init", "--quiet", str(enclosing))
        git(enclosing, "config", f"url.{self.root / 'gone'}.insteadOf", str(self.repository))
        with contextlib.chdir(enclosing):
            for pin in (self.pin(), self.pin() | {"path": "debian"}):
                with self.subTest(pin=pin):
                    self.assertEqual(update._update_ref("hello", pin), ("0" * 40, changed))

    def commit_file(self, path: str) -> str:
        """Commit a file at `path` in the repository; the hash of the commit."""
        (self.repository / path).parent.mkdir(parents=True, exist_ok=True)
        (self.repository / path).write_text(f"{path}\n")
        git(self.repository, "--literal-pathspecs", "add", path)
        git(self.repository, "commit", "--quiet", f"--message=add {path}")
        return git(self.repository, "rev-parse", "HEAD")

    def test_takes_the_newest_commit_that_changes_the_path(self) -> None:
        # A pin with `path` moves only to commits that change `path`. Commit a file in debian/, then a
        # file in src/ and an empty commit, and check that the update pins the commit that changes debian/.
        changed = self.commit_file("debian/rules")
        self.commit_file("src/main.c")
        self.commit()
        pin = self.pin() | {"path": "debian"}
        self.assertEqual(update._update_ref("hello", pin), ("0" * 40, changed))
        self.assertEqual(pin["commit"], changed)

    def test_fails_on_a_path_that_the_ref_lacks(self) -> None:
        # A packaging build of the pin fails when the pinned commit has no directory at `path`. Check that
        # the update fails on a path that no commit adds, such as a misspelled one, on a path that names a
        # file, and on a path that a commit deleted.
        with self.assertRaisesRegex(ValueError, "refs/heads/main of .* contains no directory debian"):
            update._update_ref("hello", self.pin() | {"path": "debian"})
        self.commit_file("debian/rules")
        with self.assertRaisesRegex(ValueError, "refs/heads/main of .* contains no directory debian/rules"):
            update._update_ref("hello", self.pin() | {"path": "debian/rules"})
        git(self.repository, "rm", "--quiet", "-r", "debian")
        git(self.repository, "commit", "--quiet", "--message=remove debian")
        with self.assertRaisesRegex(ValueError, "refs/heads/main of .* contains no directory debian"):
            update._update_ref("hello", self.pin() | {"path": "debian"})

    def test_reads_the_path_literally(self) -> None:
        # git reads `:debian` in a pathspec as `debian` with an empty magic prefix. Commit a file in
        # :debian/, then one in debian/, and check that the update pins the commit that changes :debian/.
        changed = self.commit_file(":debian/rules")
        self.commit_file("debian/rules")
        self.assertEqual(update._update_ref("hello", self.pin() | {"path": ":debian"}), ("0" * 40, changed))

    def test_rejects_a_path_that_is_not_a_plain_relative_path(self) -> None:
        # Check that the update rejects an absolute `path` and a `path` that is empty or not a string before
        # it fetches anything. util_test.py checks which paths are plain.
        with mock.patch.object(update, "_last_change") as last_change:
            for path in (None, "", 5, "/debian"):
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, "hello.path must be"):
                    update._update_ref("hello", self.pin() | {"path": path})
        last_change.assert_not_called()

    def test_writes_the_pin_back_to_the_data_file(self) -> None:
        data = self.root / "pins.json"
        data.write_text(json.dumps({"hello": self.pin()}))
        update.main(data, None, everything(data), False)
        self.assertEqual(json.loads(data.read_text())["hello"]["commit"], self.head)

    def project(self) -> tuple[Path, Path]:
        """Return a git repository with pins.json, which pins hello, and a committed file generated."""
        project = self.root / "project"
        git(self.root, "init", "--quiet", str(project))
        data = project / "pins.json"
        data.write_text(json.dumps({"hello": self.pin()}))
        (project / "generated").write_text("old\n")
        git(project, "add", "--all")
        git(project, "commit", "--quiet", "--message=start")
        return project, data

    def test_commits_what_regenerate_rewrote_with_the_pins(self) -> None:
        # A project rewrites files that depend on a moved pin. Check that `regenerate` gets the previous
        # and new commit of each moved pin after the data file contains the new commit, and that
        # `--commit` commits the files it returns in the same commit, including a file that git does not
        # track yet.
        project, data = self.project()
        generated = project / "generated"

        def regenerate(moved: dict[str, tuple[str, str]]) -> list[Path]:
            self.assertEqual(moved, {"hello": ("0" * 40, self.head)})
            self.assertEqual(json.loads(data.read_text())["hello"]["commit"], self.head)
            generated.write_text("new\n")
            (project / "untracked").write_text("new\n")
            return [generated, project / "untracked"]

        with mock.patch.dict(
            os.environ,
            {
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@e.st",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@e.st",
            },
        ):
            update.main(data, None, everything(data), True, regenerate)
        self.assertEqual(git(project, "status", "--porcelain"), "")
        self.assertEqual(git(project, "show", "--name-only", "--format="), "generated\npins.json\nuntracked")
        self.assertIn(
            f"- hello: {'0' * 12} → {self.head[:12]}", git(project, "show", "--format=%B", "--no-patch")
        )

    def test_a_failing_regenerate_restores_the_pins(self) -> None:
        # A second update after a failure of `regenerate` must move the pins and run `regenerate` again.
        # Check that the data file contains the previous pins after `regenerate` fails.
        project, data = self.project()
        original = data.read_text()

        def regenerate(moved: dict[str, tuple[str, str]]) -> list[Path]:
            raise SystemExit("hook failed")

        with self.assertRaisesRegex(SystemExit, "hook failed"):
            update.main(data, None, everything(data), False, regenerate)
        self.assertEqual(data.read_text(), original)

    def test_commit_needs_committed_tracked_files(self) -> None:
        # `--commit` commits every file that `regenerate` returns as it is in the working tree. Check
        # that it fails before it moves a pin when a tracked file has uncommitted changes.
        project, data = self.project()
        original = data.read_text()
        (project / "generated").write_text("edited\n")
        with self.assertRaisesRegex(SystemExit, "these have changes:\n M generated"):
            update.main(data, None, everything(data), True)
        self.assertEqual(data.read_text(), original)


class ReleasePin(unittest.TestCase):
    """The release path with GitHub stubbed out, so only tine's own decisions are under test.

    A release pin is chosen by two things: which asset in the release succeeds the pinned one, and
    (for CPython alone) the minor that the ty configuration pins the interpreter to.
    """

    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.ty_config = self.root / "ty.toml"
        self.ty_config.write_text('[environment]\npython-version = "3.14"\n')
        self.data = self.root / "tine.pins.json"

    @staticmethod
    def asset(name: str, size: int = 1) -> dict[str, object]:
        # The digest only has to be well-formed: what it hashes is never downloaded here.
        return {"name": name, "size": size, "digest": f"sha256:{'ab' * 32}"}

    @staticmethod
    def syft() -> dict[str, object]:
        """One pin whose artifact embeds the release, and which reads no ty configuration."""
        return {
            "syft": {
                "repository": "anchore/syft",
                "release": "v1.50.0",
                "platforms": {"x86_64": {"artifact": "syft_1.50.0_linux_amd64.tar.gz"}},
            },
        }

    def update(
        self, pins: Mapping[str, object], release: Mapping[str, object], *, ty_config: bool = True
    ) -> dict[str, Any]:
        """Update `pins` against one stubbed release, and return the rewritten file.

        `ty_config` off stands in for a consuming project without a ty configuration.
        """
        self.data.write_text(json.dumps(pins, indent=2) + "\n")
        with mock.patch.object(update, "_github_json", return_value=release):
            update.main(self.data, self.ty_config if ty_config else None, everything(self.data), False)
        return cast(dict[str, Any], json.loads(self.data.read_text()))

    def test_reads_the_pinned_python_minor_from_the_ty_config(self) -> None:
        """A CPython asset is matched by minor, so it comes from the file ty resolves imports with.

        Reading it anywhere else would pin an interpreter ty does not check against.
        """
        self.assertEqual(update._python_minor(self.ty_config), "3.14")

    def test_fails_on_a_ty_config_pinning_no_python(self) -> None:
        self.ty_config.write_text('[rules]\nall = "error"\n')
        with self.assertRaisesRegex(ValueError, "environment table in .*ty.toml"):
            update._python_minor(self.ty_config)

    def test_reads_pyproject_configuration_for_consuming_projects(self) -> None:
        path = self.root / "pyproject.toml"
        path.write_text('[tool.ty.environment]\npython-version = "3.13"\n')
        self.assertEqual(update._python_minor(path), "3.13")

    def test_fails_on_a_cpython_pin_with_no_ty_config(self) -> None:
        """Only a CPython pin needs a ty configuration, so the update fails on that pin alone."""
        with self.assertRaisesRegex(ValueError, "needs a ty.toml"):
            update._python_minor(None)

    def test_follows_a_cpython_asset_across_patch_and_date(self) -> None:
        pins = {
            "python3": {
                "repository": "astral-sh/python-build-standalone",
                "release": "20260805",
                "platforms": {
                    "x86_64": {
                        "artifact": "cpython-3.14.7+20260805-x86_64-unknown-linux-gnu-install_only.tar.gz",
                        "sha256": "0" * 64,
                        "size": 1,
                        "strip_prefix": "python",
                    },
                },
            },
        }
        release = {
            "tag_name": "20260814",
            "assets": [
                # A newer patch and date on the pinned platform, plus the near misses around it:
                # another minor, another platform, and an earlier patch in the same release.
                self.asset("cpython-3.14.8+20260814-x86_64-unknown-linux-gnu-install_only.tar.gz", 9),
                self.asset("cpython-3.14.6+20260814-x86_64-unknown-linux-gnu-install_only.tar.gz"),
                self.asset("cpython-3.15.0+20260814-x86_64-unknown-linux-gnu-install_only.tar.gz"),
                self.asset("cpython-3.14.8+20260814-aarch64-unknown-linux-gnu-install_only.tar.gz"),
                self.asset("cpython-3.14.8+20260814-x86_64-unknown-linux-gnu-debug-full.tar.gz"),
            ],
        }
        entry = self.update(pins, release)["python3"]["platforms"]["x86_64"]
        self.assertEqual(
            entry,
            {
                "artifact": "cpython-3.14.8+20260814-x86_64-unknown-linux-gnu-install_only.tar.gz",
                "sha256": "ab" * 32,
                "size": 9,
                "strip_prefix": "python",
            },
        )

    def test_follows_an_asset_named_after_the_release(self) -> None:
        """syft embeds the tag without its leading "v", so both spellings have to wildcard."""
        release = {
            "tag_name": "v1.51.0",
            "assets": [
                self.asset("syft_1.51.0_linux_amd64.tar.gz"),
                self.asset("syft_1.51.0_linux_arm64.tar.gz"),
            ],
        }
        data = self.update(self.syft(), release)
        self.assertEqual(data["syft"]["release"], "v1.51.0")
        self.assertEqual(data["syft"]["platforms"]["x86_64"]["artifact"], "syft_1.51.0_linux_amd64.tar.gz")

    def test_moves_a_versioned_strip_prefix_with_the_release(self) -> None:
        """gh names the top directory of its archive after the tag without its leading "v"."""
        pins = {
            "gh": {
                "repository": "cli/cli",
                "release": "v2.103.0",
                "platforms": {
                    "x86_64": {
                        "artifact": "gh_2.103.0_linux_amd64.tar.gz",
                        "sha256": "0" * 64,
                        "size": 1,
                        "strip_prefix": "gh_2.103.0_linux_amd64",
                    },
                },
            },
        }
        release = {"tag_name": "v2.103.3", "assets": [self.asset("gh_2.103.3_linux_amd64.tar.gz")]}
        entry = self.update(pins, release)["gh"]["platforms"]["x86_64"]
        self.assertEqual(entry["artifact"], "gh_2.103.3_linux_amd64.tar.gz")
        self.assertEqual(entry["strip_prefix"], "gh_2.103.3_linux_amd64")

    def test_updates_a_pin_needing_no_python_with_no_ty_config(self) -> None:
        """A consuming project can have no ty configuration."""
        release = {"tag_name": "v1.51.0", "assets": [self.asset("syft_1.51.0_linux_amd64.tar.gz")]}
        data = self.update(self.syft(), release, ty_config=False)
        self.assertEqual(data["syft"]["release"], "v1.51.0")

    def test_leaves_a_release_that_has_not_moved(self) -> None:
        pins = {
            "cargo-auditable": {
                "repository": "rust-secure-code/cargo-auditable",
                "release": "v0.7.5",
                "platforms": {
                    "x86_64": {
                        "artifact": "cargo-auditable-x86_64-unknown-linux-musl.tgz",
                        "sha256": "ab" * 32,
                        "size": 1,
                    },
                },
            },
        }
        release = {
            "tag_name": "v0.7.5",
            "assets": [self.asset("cargo-auditable-x86_64-unknown-linux-musl.tgz")],
        }
        original = json.dumps(pins, indent=2) + "\n"
        self.assertEqual(self.update(pins, release), json.loads(original))
        self.assertEqual(self.data.read_text(), original)

    def test_fails_on_a_release_missing_the_pinned_platform(self) -> None:
        release = {"tag_name": "v1.51.0", "assets": [self.asset("syft_1.51.0_linux_arm64.tar.gz")]}
        with self.assertRaises(SystemExit):
            self.update(self.syft(), release)


class UrlPin(unittest.TestCase):
    """Tests for pins that download from a plain URL, with fixtures for the index and the downloads."""

    INDEX = json.dumps(
        [{"version": version} for version in ("go1.27.10", "go1.27.9", "go1.27rc1", "go1.26.3")]
    )

    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name) / "tine.pins.json"
        self.downloads: list[str] = []

    def download(self, url: str) -> tuple[str, int]:
        self.downloads.append(url)
        return "cd" * 32, 7

    @staticmethod
    def pin(release: str, **entry: object) -> dict[str, object]:
        return {
            "url": "https://go.dev/dl",
            "release": release,
            "releases": {"url": "https://go.dev/dl/?mode=json&include=all", "pattern": "go1\\.27\\.[0-9]+"},
            "platforms": {
                "x86_64": {"artifact": f"{release}.linux-amd64.tar.gz", "strip_prefix": "go", **entry}
            },
        }

    def update(self, pin: dict[str, object], index: str = INDEX) -> dict[str, Any]:
        self.data.write_text(json.dumps({"go": pin}, indent=2) + "\n")
        with (
            mock.patch.object(update, "_read", return_value=index) as read,
            mock.patch.object(update, "_download", side_effect=self.download),
        ):
            update.main(self.data, None, everything(self.data), False)
        self.reads = [call.args[0] for call in read.call_args_list]
        return cast(dict[str, Any], json.loads(self.data.read_text()))["go"]

    def test_takes_the_highest_release_that_matches_the_pattern(self) -> None:
        pin = self.update(self.pin("go1.27.2", sha256="ab" * 32, size=1))
        self.assertEqual(self.reads, ["https://go.dev/dl/?mode=json&include=all"])
        self.assertEqual(pin["release"], "go1.27.10")
        self.assertEqual(
            pin["platforms"]["x86_64"],
            {
                "artifact": "go1.27.10.linux-amd64.tar.gz",
                "strip_prefix": "go",
                "sha256": "cd" * 32,
                "size": 7,
            },
        )
        self.assertEqual(self.downloads, ["https://go.dev/dl/go1.27.10.linux-amd64.tar.gz"])

    def test_fails_on_a_missing_artifact_of_the_newest_release(self) -> None:
        # Without signing_keys, a missing artifact means a broken pin rather than a failed build.
        missing = update._NotFound(
            "https://go.dev/dl/go1.27.10.linux-amd64.tar.gz: HTTP Error 404: Not Found"
        )
        with (
            mock.patch.object(self, "download", side_effect=missing),
            self.assertRaisesRegex(SystemExit, "go1.27.10.linux-amd64.tar.gz: HTTP Error 404"),
        ):
            self.update(self.pin("go1.27.2", sha256="ab" * 32, size=1))

    def test_leaves_a_release_that_has_not_moved(self) -> None:
        pin = self.pin("go1.27.10", sha256="ab" * 32, size=1)
        self.assertEqual(self.update(pin), pin)
        self.assertEqual(self.downloads, [])

    def test_fills_in_the_digests_of_a_pin_without_releases(self) -> None:
        pin = self.pin("go1.27.2")
        del pin["releases"]
        entry = self.update(pin)["platforms"]["x86_64"]
        self.assertEqual(self.reads, [])
        self.assertEqual(
            (entry["artifact"], entry["sha256"], entry["size"]),
            ("go1.27.2.linux-amd64.tar.gz", "cd" * 32, 7),
        )

    def test_fails_on_an_index_without_a_matching_release(self) -> None:
        pin = self.pin("go1.27.2")
        pin["releases"] = {"url": "https://go.dev/dl/?mode=json&include=all", "pattern": "go1\\.28\\.[0-9]+"}
        with self.assertRaisesRegex(SystemExit, "contains no release that matches"):
            self.update(pin)

    def test_moves_a_versioned_strip_prefix_with_the_release(self) -> None:
        pin: dict[str, object] = {
            "url": "https://nodejs.org/dist",
            "release": "v22.11.0",
            "releases": {"url": "https://nodejs.org/dist/index.json", "pattern": "v22\\.[0-9]+\\.[0-9]+"},
            "platforms": {
                "x86_64": {
                    "artifact": "v22.11.0/node-v22.11.0-linux-x64.tar.xz",
                    "sha256": "ab" * 32,
                    "size": 1,
                    "strip_prefix": "node-v22.11.0-linux-x64",
                }
            },
        }
        entry = self.update(pin, index="v22.11.0 v22.12.0")["platforms"]["x86_64"]
        self.assertEqual(entry["artifact"], "v22.12.0/node-v22.12.0-linux-x64.tar.xz")
        self.assertEqual(entry["strip_prefix"], "node-v22.12.0-linux-x64")

    def test_moves_an_artifact_named_after_the_release_without_its_v(self) -> None:
        pin = self.pin("v1.2.3", sha256="ab" * 32, size=1)
        pin["releases"] = {"url": "https://example.com/releases", "pattern": "v1\\.2\\.[0-9]+"}
        pin["platforms"] = {
            "x86_64": {"artifact": "foo-1.2.3-linux-amd64.tar.gz", "sha256": "ab" * 32, "size": 1}
        }
        entry = self.update(pin, index="v1.2.3 v1.2.4")["platforms"]["x86_64"]
        self.assertEqual((entry["artifact"], entry["sha256"]), ("foo-1.2.4-linux-amd64.tar.gz", "cd" * 32))

    def test_downloads_an_unversioned_artifact_again_when_the_release_moves(self) -> None:
        pin = self.pin("1.0.0")
        pin["releases"] = {"url": "https://example.com/releases", "pattern": "[0-9]+\\.[0-9]+\\.[0-9]+"}
        pin["platforms"] = {
            "x86_64": {"artifact": "tool-linux-amd64.tar.gz", "sha256": "ab" * 32, "size": 1}
        }
        entry = self.update(pin, index="1.0.0 1.1.0")["platforms"]["x86_64"]
        self.assertEqual(self.downloads, ["https://go.dev/dl/tool-linux-amd64.tar.gz"])
        self.assertEqual(entry["sha256"], "cd" * 32)

    def test_replaces_only_whole_releases(self) -> None:
        self.assertEqual(
            update._replace_release("tool-4-linux-amd64.tar.gz", "4", "5"), "tool-5-linux-amd64.tar.gz"
        )
        self.assertEqual(update._replace_release("tool-1.2.3.tar.gz", "1.2", "1.3"), "tool-1.2.3.tar.gz")
        self.assertEqual(
            update._replace_release("go1.27.linux-arm64.tar.gz", "go1.27", "go1.27.2"),
            "go1.27.2.linux-arm64.tar.gz",
        )

    def test_two_spellings_of_one_version_pick_the_same_release(self) -> None:
        pin = self.pin("v1.2.3", sha256="ab" * 32, size=1)
        pin["releases"] = {"url": "https://example.com/releases", "pattern": "v?1\\.2\\.[0-9]+"}
        for index in ("v1.2.4 1.2.4", "1.2.4 v1.2.4"):
            with self.subTest(index=index):
                self.assertEqual(self.update(pin, index=index)["release"], "v1.2.4")

    def test_says_that_it_only_pinned_the_digests(self) -> None:
        pin = self.pin("go1.27.2")
        del pin["releases"]
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            self.update(pin)
        self.assertEqual(printed.getvalue(), "go: pinned the digests of go1.27.2\n")


class SignedUrlPin(unittest.TestCase):
    """Tests for a URL pin whose digests come from a signed SHA256SUMS, with sqv stubbed."""

    BASE = "https://example.com/images"
    SUMS = f"{'ab' * 32}  OS_2.0_x86-64.raw.zst\n{'cd' * 32} *OS_2.0_arm64.raw.zst\n"

    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.data = self.root / "tine.pins.json"
        (self.root / "keys").mkdir()
        (self.root / "keys" / "release.asc").write_text("a key\n")
        self.index = "v1.0/ v2.0/"
        self.files = {f"{self.BASE}/v2.0/SHA256SUMS.gpg": b"\x89 a signature"}
        self.set_sums(self.SUMS)
        self.verified = 0
        self.sqv: list[list[str]] = []
        self.sizes: list[str] = []

    def set_sums(self, text: str) -> None:
        self.sums = text
        self.files[f"{self.BASE}/v2.0/SHA256SUMS"] = text.encode()

    def fetch(self, url: str) -> bytes:
        if url not in self.files:
            raise update._NotFound(f"{url}: HTTP Error 404: Not Found")
        return self.files[url]

    def run_sqv(self, command: list[str], **_: object) -> subprocess.CompletedProcess[None]:
        self.sqv.append(command)
        signature, sums = Path(command[-2]), Path(command[-1])
        self.assertEqual(signature.read_bytes(), b"\x89 a signature")
        self.assertEqual(sums.read_text(), self.sums)
        return subprocess.CompletedProcess(command, 1 - self.verified)

    def size(self, url: str) -> int:
        self.sizes.append(url)
        return 7

    def pin(self, **extra: object) -> dict[str, object]:
        return {
            "url": self.BASE,
            "release": "1.0",
            "releases": {"url": f"{self.BASE}/index.html", "pattern": "(?<=v)[0-9.]+(?=/)"},
            "signing_keys": ["keys/release.asc"],
            "platforms": {
                arch: {"artifact": f"v1.0/OS_1.0_{arch}.raw.zst", "sha256": "00" * 32, "size": 1}
                for arch in ("x86-64", "arm64")
            },
            **extra,
        }

    def update(self, pins: Mapping[str, object], verified: bool = True) -> dict[str, Any]:
        self.verified = int(verified)
        self.data.write_text(json.dumps(pins, indent=2) + "\n")
        self.printed = io.StringIO()
        with (
            mock.patch.object(update, "_read", return_value=self.index),
            mock.patch.object(update, "_fetch", side_effect=self.fetch),
            mock.patch.object(update.subprocess, "run", side_effect=self.run_sqv),
            mock.patch.object(update, "_size", side_effect=self.size),
            mock.patch.object(update, "_download", side_effect=AssertionError("downloaded an artifact")),
            contextlib.redirect_stdout(self.printed),
        ):
            update.main(self.data, None, everything(self.data), False)
        return cast(dict[str, Any], json.loads(self.data.read_text()))

    def test_takes_the_digests_from_the_signed_sums(self) -> None:
        platforms = self.update({"os": self.pin()})["os"]["platforms"]
        self.assertEqual(
            platforms,
            {
                "x86-64": {"artifact": "v2.0/OS_2.0_x86-64.raw.zst", "sha256": "ab" * 32, "size": 7},
                "arm64": {"artifact": "v2.0/OS_2.0_arm64.raw.zst", "sha256": "cd" * 32, "size": 7},
            },
        )
        self.assertEqual(
            self.sizes, [f"{self.BASE}/v2.0/OS_2.0_x86-64.raw.zst", f"{self.BASE}/v2.0/OS_2.0_arm64.raw.zst"]
        )

    def test_verifies_against_the_declared_keys_in_the_dev_box(self) -> None:
        self.update({"os": self.pin()})
        [command] = self.sqv
        self.assertEqual(
            command[1:-2],
            [
                "buck",
                "run",
                "tine//tools:dev.box",
                "--",
                "sqv",
                "--keyring",
                str(self.root / "keys" / "release.asc"),
            ],
        )

    def test_verifies_the_sums_of_a_release_once(self) -> None:
        self.update({"disk": self.pin(), "ami": self.pin()})
        self.assertEqual(len(self.sqv), 1)

    def test_skips_a_newer_release_without_sums(self) -> None:
        # The build of 3.0 failed, so its directory has no SHA256SUMS.
        self.index = "v1.0/ v2.0/ v3.0/"
        pin = self.update({"os": self.pin()})["os"]
        self.assertEqual(pin["release"], "2.0")
        self.assertEqual(pin["platforms"]["arm64"]["artifact"], "v2.0/OS_2.0_arm64.raw.zst")
        self.assertIn(
            f"os: skipping 3.0: {self.BASE}/v3.0/SHA256SUMS: HTTP Error 404", self.printed.getvalue()
        )

    def test_skips_a_newer_release_without_a_signature(self) -> None:
        del self.files[f"{self.BASE}/v2.0/SHA256SUMS.gpg"]
        self.assertEqual(self.update({"os": self.pin()})["os"], self.pin())

    def test_stays_on_the_pinned_release_when_no_newer_one_has_sums(self) -> None:
        self.index = "v1.0/ v3.0/"
        self.assertEqual(self.update({"os": self.pin()})["os"], self.pin())
        self.assertTrue(self.printed.getvalue().endswith("os: 1.0 is up to date\n"))
        self.assertEqual(self.sqv, [])

    def test_fails_on_a_pinned_release_without_sums(self) -> None:
        # Filling in the digests of the pinned release has no other release to fall back to.
        pin = self.pin(release="3.0", platforms={"arm64": {"artifact": "v3.0/OS_3.0_arm64.raw.zst"}})
        self.index = "v3.0/"
        with self.assertRaisesRegex(SystemExit, "v3.0/SHA256SUMS: HTTP Error 404"):
            self.update({"os": pin})

    def test_fails_on_a_signature_by_no_declared_key(self) -> None:
        with self.assertRaisesRegex(SystemExit, "SHA256SUMS: no valid signature by .*release.asc"):
            self.update({"os": self.pin()}, verified=False)

    def test_fails_on_an_artifact_the_sums_do_not_list(self) -> None:
        self.set_sums(f"{'ab' * 32}  OS_2.0_x86-64.raw.zst\n")
        with self.assertRaisesRegex(SystemExit, "v2.0/SHA256SUMS lists no OS_2.0_arm64.raw.zst"):
            self.update({"os": self.pin()})

    def test_fails_on_a_malformed_line(self) -> None:
        self.set_sums("not a digest  OS_2.0_x86-64.raw.zst\n")
        with self.assertRaisesRegex(SystemExit, "cannot parse line 'not a digest"):
            self.update({"os": self.pin()})

    def test_fails_on_a_name_listed_with_two_digests(self) -> None:
        self.set_sums(self.SUMS + f"{'ef' * 32}  OS_2.0_x86-64.raw.zst\n")
        with self.assertRaisesRegex(SystemExit, "lists OS_2.0_x86-64.raw.zst twice"):
            self.update({"os": self.pin()})

    def test_fails_on_a_missing_key_file(self) -> None:
        with self.assertRaisesRegex(SystemExit, "signing key .*gone.asc does not exist"):
            self.update({"os": self.pin(signing_keys=["keys/gone.asc"])})


class Download(unittest.TestCase):
    """Tests for the transfer checks, with a fixture in place of the HTTP response."""

    @staticmethod
    def response(body: bytes, length: int | None = None, error: Exception | None = None) -> mock.MagicMock:
        stream = io.BytesIO(body)

        def read(amount: int) -> bytes:
            chunk = stream.read(amount)
            if not chunk and error is not None:
                raise error
            return chunk

        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.headers = {} if length is None else {"Content-Length": str(length)}
        response.read.side_effect = read
        return response

    def test_hashes_the_whole_body(self) -> None:
        with mock.patch.object(update, "urlopen", return_value=self.response(b"abc", 3)):
            self.assertEqual(
                update._download("https://example.com/a"), (update.hashlib.sha256(b"abc").hexdigest(), 3)
            )

    def test_fails_on_a_body_shorter_than_its_length(self) -> None:
        with (
            mock.patch.object(update, "urlopen", return_value=self.response(b"abc", 10)),
            self.assertRaisesRegex(ValueError, "https://example.com/a: received 3 of 10 bytes"),
        ):
            update._download("https://example.com/a")

    def test_sizes_a_file_with_a_head_request(self) -> None:
        with mock.patch.object(update, "urlopen", return_value=self.response(b"", 352789329)) as urlopen:
            self.assertEqual(update._size("https://example.com/a"), 352789329)
        self.assertEqual(urlopen.call_args.kwargs["method"], "HEAD")

    def test_fails_on_a_head_response_without_a_length(self) -> None:
        with (
            mock.patch.object(update, "urlopen", return_value=self.response(b"")),
            self.assertRaisesRegex(ValueError, "https://example.com/a: the server states no size"),
        ):
            update._size("https://example.com/a")

    def test_tells_a_missing_file_from_other_failures(self) -> None:
        def error(code: int) -> urllib.error.HTTPError:
            return urllib.error.HTTPError("https://example.com/a", code, "", email.message.Message(), None)

        with (
            mock.patch.object(update, "urlopen", side_effect=error(404)),
            self.assertRaisesRegex(update._NotFound, "^https://example.com/a: HTTP Error 404"),
        ):
            update._read("https://example.com/a")
        with mock.patch.object(update, "urlopen", side_effect=error(503)):
            with self.assertRaisesRegex(ValueError, "HTTP Error 503") as raised:
                update._read("https://example.com/a")
        self.assertNotIsInstance(raised.exception, update._NotFound)

    def test_names_the_url_of_a_broken_transfer(self) -> None:
        response = self.response(b"", error=http.client.IncompleteRead(b""))
        with (
            mock.patch.object(update, "urlopen", return_value=response),
            self.assertRaisesRegex(ValueError, "^https://example.com/index: IncompleteRead"),
        ):
            update._read("https://example.com/index")


if __name__ == "__main__":
    unittest.main()
