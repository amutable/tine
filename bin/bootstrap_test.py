# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for `bootstrap.py`.

    buck test tine//bin:test

Each test clones from a real git repository in a temporary directory, and `os.execv` is replaced by a
function that records its arguments.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from typing import override

import bootstrap


def git(*args: str, cwd: Path) -> str:
    command = ["git", "-c", "user.name=t", "-c", "user.email=t@e.st", *args]
    return subprocess.run(command, cwd=cwd, check=True, text=True, stdout=subprocess.PIPE).stdout.strip()


class Handover(Exception):
    """Raised by the replacement of `os.execv`, so that `bootstrap.main()` returns to the test."""


class TestBootstrap(unittest.TestCase):
    @override
    def setUp(self) -> None:
        # Keep the git configuration of the host out of the tests.
        isolated = unittest.mock.patch.dict(
            os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        )
        isolated.start()
        self.addCleanup(isolated.stop)
        directory = tempfile.TemporaryDirectory(prefix="tine-bootstrap-test.")
        self.addCleanup(directory.cleanup)
        # The bootstrap resolves symlinks in its own path, so the tests must compare against
        # resolved paths.
        root = Path(directory.name).resolve()

        self.origin = root / "origin"
        self.origin.mkdir()
        git("init", "--quiet", "--initial-branch=main", cwd=self.origin)
        self.first = self.commit()

        self.project = root / "project"
        self.project.mkdir()
        (self.project / ".buckconfig").touch()
        self.directory = self.project
        self.script = self.project / "bin" / "tine"
        self.script.parent.mkdir(parents=True)
        self.script.touch()
        self.pin(self.first)

    def commit(self) -> str:
        git("commit", "--quiet", "--allow-empty", "--message=a change", cwd=self.origin)
        return git("rev-parse", "HEAD", cwd=self.origin)

    def pin(self, commit: str) -> None:
        spec = {"repository": str(self.origin), "ref": "main", "commit": commit}
        (self.directory / "tine.lock.json").write_text(json.dumps({"tine": spec}))

    def run_bootstrap(self, *arguments: str) -> tuple[str, list[str]]:
        """Run the bootstrap and return the command and arguments it passes to `os.execv`."""
        handed: list[tuple[str, list[str]]] = []

        def execv(command: Path, argv: list[str]) -> None:
            handed.append((str(command), argv))
            raise Handover

        with (
            unittest.mock.patch.object(bootstrap, "__file__", str(self.script)),
            unittest.mock.patch.object(sys, "argv", [str(self.script), *arguments]),
            unittest.mock.patch.object(os, "execv", execv),
            self.assertRaises(Handover),
        ):
            bootstrap.main()
        return handed[0]

    def head(self) -> str:
        return git("rev-parse", "HEAD", cwd=self.directory / "tine")

    def test_it_clones_the_pin_and_hands_over_to_its_command(self) -> None:
        self.commit()
        command, argv = self.run_bootstrap("buck", "build")
        self.assertEqual(self.head(), self.first)
        self.assertEqual(command, str(self.project / "tine" / "bin" / "tine"))
        self.assertEqual(argv, [command, "buck", "build"])

    def test_it_runs_from_the_tine_directory_of_a_project(self) -> None:
        # A project can keep bin/tine and tine.lock.json in its tine/ directory. Check that the
        # bootstrap clones the pin into tine/tine/, and that a first run stages the clone in the
        # .buck directory of the project root.
        self.directory = self.project / "tine"
        self.script = self.directory / "bin" / "tine"
        self.script.parent.mkdir(parents=True)
        self.script.touch()
        self.pin(self.first)
        command, _ = self.run_bootstrap()
        self.assertEqual(command, str(self.directory / "tine" / "bin" / "tine"))
        self.assertEqual(self.head(), self.first)
        self.assertEqual(list((self.project / ".buck").iterdir()), [])
        self.assertFalse((self.directory / ".buck").exists())

    def test_it_finds_the_project_from_a_symlink(self) -> None:
        link = self.project.parent / "link"
        link.symlink_to(self.script)
        with unittest.mock.patch.object(self, "script", link):
            self.run_bootstrap()
        self.assertEqual(self.head(), self.first)

    def test_it_moves_its_checkout_to_a_new_pin(self) -> None:
        self.run_bootstrap()
        second = self.commit()
        self.pin(second)
        self.run_bootstrap()
        self.assertEqual(self.head(), second)

    def test_it_leaves_a_commit_of_a_developer_alone(self) -> None:
        self.run_bootstrap()
        (self.project / "tine" / "work").write_text("work")
        git("add", "work", cwd=self.project / "tine")
        git("commit", "--quiet", "--message=work", cwd=self.project / "tine")
        work = self.head()
        self.pin(self.commit())
        self.run_bootstrap()
        self.assertEqual(self.head(), work)

    def test_it_leaves_a_branch_alone(self) -> None:
        # A checkout on a branch stays where it is, and every run warns that it is not at the pin.
        self.run_bootstrap()
        git("switch", "--quiet", "--create", "work", cwd=self.project / "tine")
        second = self.commit()
        self.pin(second)
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.run_bootstrap()
        self.assertEqual(self.head(), self.first)
        self.assertIn(f"is at {self.first[:12]}, but tine.lock.json pins {second[:12]}", stderr.getvalue())

    def test_it_leaves_uncommitted_changes_alone(self) -> None:
        self.run_bootstrap()
        (self.project / "tine" / "work").write_text("work")
        self.pin(self.commit())
        self.run_bootstrap()
        self.assertEqual(self.head(), self.first)

    def test_a_checkout_moved_to_the_pin_by_hand_follows_later_pins(self) -> None:
        # A developer leaves a branch by checking out the pin by hand, as the README describes. Check
        # that the bootstrap moves the checkout from there to the next pin.
        self.run_bootstrap()
        git("switch", "--quiet", "--create", "work", cwd=self.project / "tine")
        second = self.commit()
        self.pin(second)
        self.run_bootstrap()
        self.assertEqual(self.head(), self.first)
        git("fetch", "--quiet", cwd=self.project / "tine")
        git("checkout", "--quiet", "--detach", second, cwd=self.project / "tine")
        self.run_bootstrap()
        third = self.commit()
        self.pin(third)
        self.run_bootstrap()
        self.assertEqual(self.head(), third)

    def test_it_follows_a_pin_into_another_repository(self) -> None:
        # A project can move the pin to a fork. Check that the checkout fetches the new pin from
        # the fork, which the old origin does not have.
        self.run_bootstrap()
        fork = self.origin.parent / "fork"
        git("clone", "--quiet", str(self.origin), str(fork), cwd=self.origin.parent)
        git("commit", "--quiet", "--allow-empty", "--message=fork", cwd=fork)
        commit = git("rev-parse", "HEAD", cwd=fork)
        spec = {"repository": str(fork), "ref": "main", "commit": commit}
        (self.directory / "tine.lock.json").write_text(json.dumps({"tine": spec}))
        self.run_bootstrap()
        self.assertEqual(self.head(), commit)

    def test_it_runs_the_old_pin_when_the_new_one_cannot_be_fetched(self) -> None:
        # A machine can be offline when the pin moves. Check that the bootstrap warns, leaves the
        # checkout at the old pin and still runs it, and that a later run reaches the new pin.
        self.run_bootstrap()
        second = self.commit()
        self.pin(second)
        offline = self.origin.parent / "offline"
        self.origin.rename(offline)
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            command, _ = self.run_bootstrap()
        self.assertEqual(command, str(self.project / "tine" / "bin" / "tine"))
        self.assertEqual(self.head(), self.first)
        self.assertIn(f"is at {self.first[:12]}, but tine.lock.json pins {second[:12]}", stderr.getvalue())
        offline.rename(self.origin)
        self.run_bootstrap()
        self.assertEqual(self.head(), second)

    def test_ctrl_c_does_not_reach_a_checkout(self) -> None:
        # git updates the work tree before it moves HEAD. An interrupted checkout leaves changed
        # files, and the bootstrap then leaves the checkout alone on every later run. Check that
        # `git checkout` runs in a process group of its own. Ctrl-C in a terminal does not send
        # SIGINT to that process group.
        with unittest.mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
            self.run_bootstrap()
        groups = {
            verb: call.kwargs["process_group"]
            for call in popen.call_args_list
            for verb in ("clone", "checkout")
            if verb in call.args[0]
        }
        self.assertEqual(groups["checkout"], 0)
        self.assertIsNone(groups["clone"])

    def test_it_takes_over_a_checkout_that_it_did_not_clone(self) -> None:
        # A project that switches from a submodule or from a script of its own already has a
        # checkout at the pin, without the ref that the bootstrap writes. Check that the bootstrap
        # moves that checkout to the next pin.
        git("clone", "--quiet", str(self.origin), str(self.project / "tine"), cwd=self.project)
        git("checkout", "--quiet", "--detach", self.first, cwd=self.project / "tine")
        self.run_bootstrap()
        second = self.commit()
        self.pin(second)
        self.run_bootstrap()
        self.assertEqual(self.head(), second)

    def test_it_runs_a_checkout_that_is_no_git_repository(self) -> None:
        command = self.project / "tine" / "bin" / "tine"
        command.parent.mkdir(parents=True)
        command.write_text("#!/bin/true\n")
        handed, _ = self.run_bootstrap()
        self.assertEqual(handed, str(command))
        self.assertFalse((self.project / ".buck").exists())

    def test_a_first_run_that_fails_leaves_no_checkout_behind(self) -> None:
        self.pin("0" * 40)
        with self.assertRaises(SystemExit):
            self.run_bootstrap()
        self.assertFalse((self.project / "tine").exists())
        self.assertEqual(list((self.project / ".buck").iterdir()), [])
        # No checkout is left, so the next run clones again and reaches the pin.
        self.pin(self.first)
        self.run_bootstrap()
        self.assertEqual(self.head(), self.first)

    def test_the_repository_a_hook_runs_in_is_not_the_checkout(self) -> None:
        git("init", "--quiet", cwd=self.project)
        hook = {
            "GIT_DIR": str(self.project / ".git"),
            "GIT_INDEX_FILE": str(self.project / ".git" / "index"),
        }
        with unittest.mock.patch.dict(os.environ, hook):
            self.run_bootstrap()
        self.assertEqual(self.head(), self.first)


if __name__ == "__main__":
    unittest.main()
