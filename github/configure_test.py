# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for `tine//github:configure`."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, override
from unittest import mock

import configure

# WORKFLOW contains one line of each kind that write_project() rewrites in a copy for a project.
WORKFLOW = """steps:
  - run: bin/tine help
  - uses: ./.github/actions/gh-runner-setup
  - run: bin/tine buck run tine//github:pull-request -- --command 'bin/tine bump --all --commit'
"""

# A gh that answers like GitHub for one repository. It keeps the repository's deploy keys and secrets
# in the JSON file that FAKE_GH_STATE names, and fails the command that FAKE_GH_FAIL names.
FAKE_GH = """
import json, os, sys

path = os.environ["FAKE_GH_STATE"]
with open(path) as stream:
    state = json.load(stream)
command = " ".join(sys.argv[1:])
state["calls"].append(command)
stdin = sys.stdin.read() if "--input" in sys.argv or sys.argv[1:3] == ["secret", "set"] else ""
if os.environ.get("FAKE_GH_FAIL") and command.startswith(os.environ["FAKE_GH_FAIL"]):
    sys.exit(1)
if sys.argv[1:3] == ["repo", "view"]:
    print(json.dumps({"nameWithOwner": "o/r", "defaultBranchRef": {"name": "main"}}))
elif command == "api repos/o/r/environments/self/deployment-branch-policies":
    print(json.dumps({"branch_policies": state["policies"]}))
elif sys.argv[1:4] == ["api", "--method", "POST"]:
    state["policies"].append({"name": "main", "type": "branch"})
elif command == "api --paginate --slurp repos/o/r/keys":
    print(json.dumps([state["keys"]]))
elif sys.argv[1:3] == ["secret", "list"]:
    print(json.dumps([{"name": name} for name in state["secrets"]]))
elif sys.argv[1:4] == ["repo", "deploy-key", "add"]:
    title = sys.argv[sys.argv.index("--title") + 1]
    state["keys"].append({"id": max([0] + [key["id"] for key in state["keys"]]) + 1, "title": title})
elif sys.argv[1:4] == ["repo", "deploy-key", "delete"]:
    state["keys"] = [key for key in state["keys"] if key["id"] != int(sys.argv[-1])]
elif sys.argv[1:3] == ["secret", "set"]:
    assert "PRIVATE KEY" in stdin
    state["secrets"][sys.argv[3]] = state["keys"][-1]["id"]
with open(path, "w") as stream:
    json.dump(state, stream)
"""


class SetupDeployKeyTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.gh = self.directory / "gh"
        self.gh.write_text(f"#!{sys.executable}\n{FAKE_GH}")
        self.gh.chmod(0o755)
        self.state = self.directory / "state.json"
        self.write_state({"calls": [], "policies": [], "keys": [], "secrets": {}})
        self.enterContext(mock.patch.dict(os.environ, {"FAKE_GH_STATE": str(self.state)}))

    def write_state(self, state: dict[str, Any]) -> None:
        self.state.write_text(json.dumps(state))

    def read_state(self) -> dict[str, Any]:
        return json.loads(self.state.read_text())

    def setup(self, rotate: bool = False) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            configure.setup_deploy_key(str(self.gh), self.directory, rotate)

    def test_a_first_run_adds_a_key_and_its_secret(self) -> None:
        self.setup()
        state = self.read_state()
        self.assertEqual(state["keys"], [{"id": 1, "title": configure.TITLE}])
        self.assertEqual(state["secrets"], {configure.SECRET: 1})
        self.assertEqual(state["policies"], [{"name": "main", "type": "branch"}])

    def test_a_second_run_leaves_the_key_alone(self) -> None:
        self.setup()
        self.setup()
        self.assertEqual(self.read_state()["secrets"], {configure.SECRET: 1})

    def test_rotation_replaces_the_key(self) -> None:
        self.setup()
        self.setup(rotate=True)
        state = self.read_state()
        self.assertEqual(state["keys"], [{"id": 2, "title": configure.TITLE}])
        self.assertEqual(state["secrets"], {configure.SECRET: 2})

    def test_a_failed_rotation_keeps_the_key_that_the_secret_holds(self) -> None:
        self.setup()
        with mock.patch.dict(os.environ, {"FAKE_GH_FAIL": "secret set"}):
            with self.assertRaises(subprocess.CalledProcessError):
                self.setup(rotate=True)
        state = self.read_state()
        self.assertIn(state["secrets"][configure.SECRET], [key["id"] for key in state["keys"]])


class ProjectTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cell = self.root / "tine"
        self.workflows = self.root / ".github" / "workflows"
        (self.root / "bin").mkdir()
        (self.root / "bin" / "tine").write_text("#!/usr/bin/python3\n")
        (self.root / "tine.toml").write_text('[buckconfig.cells]\nroot = "."\ntine = "tine"\n')

    def write(self, update: bool = False) -> None:
        sources = self.cell / configure.WORKFLOWS
        sources.mkdir(parents=True, exist_ok=True)
        for name in configure.NAMES:
            (sources / f"{name}.yml").write_text(WORKFLOW)
        configure.check_project(self.root, self.cell)
        with contextlib.redirect_stdout(io.StringIO()):
            configure.write_project(self.root, self.cell, update)

    def add_catalog(self, path: str) -> None:
        with (self.root / "tine.toml").open("a") as stream:
            stream.write(f'catalog = "{path}"\n')

    def test_writes_bump_only_without_own_catalog(self) -> None:
        self.write()
        self.assertEqual(sorted(path.name for path in self.workflows.iterdir()), ["bump.yml"])
        text = (self.workflows / "bump.yml").read_text()
        self.assertNotIn(configure.ACTIONS, text)
        self.assertIn("uses: ./tine/.github/actions/gh-runner-setup", text)

    def test_writes_refresh_with_own_catalog(self) -> None:
        self.add_catalog("catalog")
        self.write()
        names = sorted(path.name for path in self.workflows.iterdir())
        self.assertEqual(names, ["bump.yml", "refresh-catalog.yml"])

    def test_catalog_in_checkout_is_not_own(self) -> None:
        self.add_catalog("./tine/catalog")
        self.assertFalse(configure.own_catalog(self.root, self.cell))

    def test_leaves_existing_workflow_alone(self) -> None:
        self.workflows.mkdir(parents=True)
        (self.workflows / "bump.yml").write_text("ours\n")
        self.write()
        self.assertEqual((self.workflows / "bump.yml").read_text(), "ours\n")

    def test_rewrites_a_generated_copy(self) -> None:
        # Check that an update rewrites an outdated copy that starts with the @generated line, and
        # that the rewritten copy starts with the line again.
        self.write()
        path = self.workflows / "bump.yml"
        written = path.read_text()
        self.assertTrue(written.startswith(configure.GENERATED))
        path.write_text(configure.GENERATED + "old\n")
        self.write(update=True)
        self.assertEqual(path.read_text(), written)

    def test_an_update_writes_no_missing_workflow(self) -> None:
        # A project can delete a workflow that it does not want. Check that the update from `tine
        # bump` does not bring the workflow back.
        self.add_catalog("catalog")
        self.write(update=True)
        self.assertFalse(self.workflows.exists())

    def test_a_project_that_keeps_its_configuration_in_tine(self) -> None:
        # A project can keep tine.toml and bin/tine in its tine/ directory, with the checkout in
        # tine/tine/. Check that the copied workflows run tine/bin/tine and the action in tine/tine/.
        config = self.root / "tine"
        (config / "bin").mkdir(parents=True)
        (self.root / "bin" / "tine").rename(config / "bin" / "tine")
        (self.root / "tine.toml").unlink()
        cells = '[buckconfig.cells]\nroot = "."\ntine = "tine/tine"\ncatalog = "tine/catalog"\n'
        (config / "tine.toml").write_text(cells)
        self.cell = config / "tine"
        self.write()
        names = sorted(path.name for path in self.workflows.iterdir())
        self.assertEqual(names, ["bump.yml", "refresh-catalog.yml"])
        text = (self.workflows / "bump.yml").read_text()
        self.assertIn("uses: ./tine/tine/.github/actions/gh-runner-setup", text)
        self.assertIn("run: tine/bin/tine help", text)
        self.assertIn("--command 'tine/bin/tine bump --all --commit'", text)
        self.assertNotRegex(text, r"(?<![\w/])bin/tine")

    def test_refuses_symlinked_command(self) -> None:
        (self.root / "bin" / "tine").unlink()
        (self.root / "bin" / "tine").symlink_to("../tine/bin/tine")
        with self.assertRaises(SystemExit):
            self.write()


if __name__ == "__main__":
    unittest.main()
