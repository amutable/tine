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


if __name__ == "__main__":
    unittest.main()
