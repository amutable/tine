# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for `tine//github:configure`."""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, override
from unittest import mock

import configure

# WORKFLOW contains one line of each kind that write_project() rewrites in a copy for a project.
WORKFLOW = f"""steps:
  - uses: actions/checkout
  {configure.CREDENTIALS}
  - run: bin/tine help
  - uses: ./.github/actions/gh-runner-setup
  - run: bin/tine buck run tine//github:pull-request -- --command 'bin/tine bump --all --commit'
"""
# The copy of WORKFLOW in a project without [github.credentials].
COPY = (
    configure.GENERATED
    + """steps:
  - uses: actions/checkout
  - run: bin/tine help
  - uses: ./tine/.github/actions/gh-runner-setup
  - run: bin/tine buck run tine//github:pull-request -- --command 'bin/tine bump --all --commit'
"""
)
FIRMWARE = "https://github.com/acme/firmware"
# REAL_WORKFLOWS contains tine's own workflows.
REAL_WORKFLOWS = Path(os.environ["TINE_WORKFLOWS"]) / configure.WORKFLOWS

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
    info = {"nameWithOwner": "o/r", "defaultBranchRef": {"name": "main"}}
    print(json.dumps(info | {"viewerPermission": state.get("permission", "ADMIN")}))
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

    def test_a_login_without_admin_rights_changes_nothing(self) -> None:
        # Only an admin can create the environment and the deploy key. A gh login with write rights must
        # fail with a message that names the missing rights, before it makes any change on GitHub.
        self.write_state({"calls": [], "policies": [], "keys": [], "secrets": {}, "permission": "WRITE"})
        with self.assertRaises(SystemExit) as raised:
            self.setup()
        self.assertIn("needs admin rights on o/r", str(raised.exception))
        self.assertIn("only has write rights", str(raised.exception))
        state = self.read_state()
        self.assertEqual([call.split()[:2] for call in state["calls"]], [["repo", "view"]])
        self.assertEqual(state["policies"], [])
        self.assertEqual(state["keys"], [])


class ProjectTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cell = self.root / "tine"
        self.sources = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in configure.NAMES:
            (self.sources / f"{name}.yml").write_text(WORKFLOW)
        self.workflows = self.root / ".github" / "workflows"
        (self.root / "bin").mkdir()
        (self.root / "bin" / "tine").write_text("#!/usr/bin/python3\n")
        (self.root / "tine.toml").write_text('[buckconfig.cells]\nroot = "."\ntine = "tine"\n')

    def write(self, update: bool = False) -> None:
        configure.check_project(self.root, self.cell)
        table = configure.credentials(self.cell)
        with contextlib.redirect_stdout(io.StringIO()):
            configure.write_project(self.root, self.cell, self.sources, table, update)

    def step(self) -> list[str]:
        """Return the lines of the credentials step in the copy of bump.yml."""
        text = (self.workflows / "bump.yml").read_text()
        start = text.index("  - name: Set up git credentials")
        return text[start : text.index("  - run: ", start)].splitlines()

    def add_catalog(self, path: str) -> None:
        with (self.root / "tine.toml").open("a") as stream:
            stream.write(f'catalog = "{path}"\n')

    def add_credentials(self, entries: dict[str, str], config: Path | None = None) -> None:
        with (config or self.root / "tine.toml").open("a") as stream:
            stream.write("[github.credentials]\n")
            # JSON strings are TOML strings, also for URLs with quotes in them.
            stream.writelines(
                f"{json.dumps(url)} = {json.dumps(secret)}\n" for url, secret in entries.items()
            )

    def test_without_credentials_the_copy_has_no_step(self) -> None:
        # A project without [github.credentials] gets a copy without the CREDENTIALS line and without
        # a credentials step.
        self.write()
        self.assertEqual((self.workflows / "bump.yml").read_text(), COPY)

    def test_copies_of_the_real_workflows(self) -> None:
        # Copy tine's real workflows from the output of tine//:workflows into a project. Check that each
        # copy starts with the GENERATED line and uses the actions in the tine cell.
        self.add_catalog("catalog")
        self.sources = REAL_WORKFLOWS
        self.write()
        for name in configure.NAMES:
            text = (self.workflows / f"{name}.yml").read_text()
            self.assertTrue(text.startswith(configure.GENERATED))
            self.assertIn("uses: ./tine/.github/actions/gh-runner-setup ", text)

    def test_one_credential(self) -> None:
        # Check that the step goes between the checkout and the first bin/tine command, that it reads
        # the token from its own environment only, that it fails on an empty token, and that it
        # rewrites only the URL of the repository.
        self.add_credentials({FIRMWARE: "FIRMWARE_TOKEN"})
        self.write()
        step = (
            "  - name: Set up git credentials for private repositories\n"
            "    env:\n"
            "      TINE_TOKEN_1: ${{ secrets.FIRMWARE_TOKEN }}\n"
            "    run: |\n"
            '      : "${TINE_TOKEN_1:?the secret FIRMWARE_TOKEN is empty or missing}"\n'
            '      git config --global "url.https://x-access-token:${TINE_TOKEN_1}@github.com/acme/'
            'firmware.insteadOf" "https://github.com/acme/firmware"\n'
            "\n"
        )
        expected = COPY.replace("  - run: bin/tine help\n", step + "  - run: bin/tine help\n")
        self.assertEqual((self.workflows / "bump.yml").read_text(), expected)

    def test_two_credentials(self) -> None:
        # Two repositories with their own secrets get one environment variable and one rewrite each.
        # Check that each rewrite uses the token of its own repository's secret.
        self.add_credentials(
            {FIRMWARE: "FIRMWARE_TOKEN", "https://github.com/acme/bootloader": "BOOTLOADER_TOKEN"}
        )
        self.write()
        self.assertEqual(
            self.step()[1:],
            [
                "    env:",
                "      TINE_TOKEN_1: ${{ secrets.FIRMWARE_TOKEN }}",
                "      TINE_TOKEN_2: ${{ secrets.BOOTLOADER_TOKEN }}",
                "    run: |",
                '      : "${TINE_TOKEN_1:?the secret FIRMWARE_TOKEN is empty or missing}"',
                '      : "${TINE_TOKEN_2:?the secret BOOTLOADER_TOKEN is empty or missing}"',
                '      git config --global "url.https://x-access-token:${TINE_TOKEN_1}@github.com/acme/'
                'firmware.insteadOf" "https://github.com/acme/firmware"',
                '      git config --global "url.https://x-access-token:${TINE_TOKEN_2}@github.com/acme/'
                'bootloader.insteadOf" "https://github.com/acme/bootloader"',
                "",
            ],
        )
        # The secrets appear in the env of the step and nowhere else.
        self.assertEqual((self.workflows / "bump.yml").read_text().count("secrets."), 2)

    def test_a_url_that_contains_bin_tine(self) -> None:
        # In the tine/ layout, configure replaces bin/tine with tine/bin/tine in the copy. Check that
        # the replacement leaves a URL that contains bin/tine alone.
        config = self.root / "tine"
        (config / "bin").mkdir(parents=True)
        (self.root / "bin" / "tine").rename(config / "bin" / "tine")
        (self.root / "tine.toml").rename(config / "tine.toml")
        self.add_credentials({"https://git.example.org/bin/tine": "TINE_GIT_TOKEN"}, config / "tine.toml")
        self.cell = config / "tine"
        self.write()
        self.assertIn('"https://git.example.org/bin/tine"', self.step()[-2])

    def test_rejects_bad_urls(self) -> None:
        # Each URL goes into a shell command and into a workflow file, and git rewrites every URL that
        # starts with it. Check that configure refuses each URL below.
        for url in (
            "http://github.com/acme/firmware",
            "git@github.com:acme/firmware",
            # The next two URLs contain characters that could end the shell quotes or start a GitHub
            # expression.
            "https://github.com/acme/${{ github.token }}",
            'https://github.com/acme/a"b',
            # The rewrite adds a user name of its own, so the URL must not contain one.
            "https://user@github.com/acme/firmware",
            # A URL without a path also matches the URLs of other hosts.
            "https://github.com",
            # A URL with a trailing / never matches a pin.
            "https://github.com/acme/firmware/",
        ):
            with self.subTest(url=url):
                (self.root / "tine.toml").write_text("")
                self.add_credentials({url: "FIRMWARE_TOKEN"})
                with self.assertRaisesRegex(SystemExit, re.escape(f"{url} is not https://")):
                    self.write()

    def test_rejects_bad_secret_names(self) -> None:
        # GitHub refuses secret names that start with a digit or with GITHUB_, and names with characters
        # other than letters, digits and underscores. Check that configure refuses each name below.
        for secret in ("1TOKEN", "GITHUB_TOKEN", "github_token", "FIRMWARE-TOKEN", "A B", ""):
            with self.subTest(secret=secret):
                (self.root / "tine.toml").write_text("")
                self.add_credentials({FIRMWARE: secret})
                with self.assertRaisesRegex(SystemExit, "is not a GitHub secret name"):
                    self.write()

    def test_rejects_a_credentials_value_that_is_not_a_table(self) -> None:
        # Write a string in place of the [github.credentials] table, and check that configure fails.
        (self.root / "tine.toml").write_text('[github]\ncredentials = "FIRMWARE_TOKEN"\n')
        with self.assertRaisesRegex(SystemExit, r"\[github.credentials\] in .* is not a table"):
            self.write()

    def test_rejects_unknown_keys(self) -> None:
        # A misspelled table name would leave the copies without the step. Check that configure fails.
        (self.root / "tine.toml").write_text(f'[github.credential]\n"{FIRMWARE}" = "FIRMWARE_TOKEN"\n')
        with self.assertRaisesRegex(SystemExit, "has unsupported keys: credential"):
            self.write()

    def test_an_update_adds_the_step(self) -> None:
        # A project adds [github.credentials] after configure wrote its copies. Check that the update
        # from `tine bump` adds the step to a copy with the @generated line, and leaves a copy without
        # the line alone.
        self.add_catalog("catalog")
        self.write()
        (self.workflows / "refresh-catalog.yml").write_text("ours\n")
        self.add_credentials({FIRMWARE: "FIRMWARE_TOKEN"})
        self.write(update=True)
        self.assertIn("      TINE_TOKEN_1: ${{ secrets.FIRMWARE_TOKEN }}", self.step())
        self.assertEqual((self.workflows / "refresh-catalog.yml").read_text(), "ours\n")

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
        # The credentials come from tine/tine.toml as well.
        self.add_credentials({FIRMWARE: "FIRMWARE_TOKEN"}, config / "tine.toml")
        self.cell = config / "tine"
        self.write()
        names = sorted(path.name for path in self.workflows.iterdir())
        self.assertEqual(names, ["bump.yml", "refresh-catalog.yml"])
        text = (self.workflows / "bump.yml").read_text()
        self.assertIn("      TINE_TOKEN_1: ${{ secrets.FIRMWARE_TOKEN }}", self.step())
        self.assertIn("uses: ./tine/tine/.github/actions/gh-runner-setup", text)
        self.assertIn("run: tine/bin/tine help", text)
        self.assertIn("--command 'tine/bin/tine bump --all --commit'", text)
        self.assertNotRegex(text, r"(?<![\w/])bin/tine")

    def test_fails_on_a_workflow_without_a_rewritten_line(self) -> None:
        # configure rewrites ACTIONS, COMMAND and CREDENTIALS in each of tine's workflows. Remove each line
        # from the workflows in turn, and check that configure fails and writes no copy.
        for old in (configure.ACTIONS, configure.COMMAND, configure.CREDENTIALS):
            with self.subTest(old=old):
                for name in configure.NAMES:
                    (self.sources / f"{name}.yml").write_text(WORKFLOW.replace(old, "x"))
                with self.assertRaisesRegex(SystemExit, f"contains no {re.escape(repr(old))}"):
                    self.write()
                self.assertFalse(self.workflows.exists())

    def test_refuses_symlinked_command(self) -> None:
        (self.root / "bin" / "tine").unlink()
        (self.root / "bin" / "tine").symlink_to("../tine/bin/tine")
        with self.assertRaises(SystemExit):
            self.write()


if __name__ == "__main__":
    unittest.main()
