# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for `tine github`."""

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, override
from unittest import mock

import configure

# WORKFLOW contains one line of each kind that write_project() rewrites in a copy for a project.
WORKFLOW = f"""{configure.GUARD}
steps:
  - uses: actions/checkout
  {configure.CREDENTIALS}
  - run: bin/tine help
  - uses: ./.github/actions/gh-runner-setup
  - run: bin/tine github pull-request --command 'bin/tine bump --all --commit'
"""
# CONFIG is the tine.toml of a project in the repository acme/os.
CONFIG = '[github]\nrepository = "acme/os"\n[buckconfig.cells]\nroot = "."\ntine = "tine"\n'
# COPY is the copy of WORKFLOW in a project with CONFIG and without [github.credentials].
COPY = (
    configure.GENERATED
    + """if: github.repository == 'acme/os'
steps:
  - uses: actions/checkout
  - run: bin/tine help
  - uses: ./tine/.github/actions/gh-runner-setup
  - run: bin/tine github pull-request --command 'bin/tine bump --all --commit'
"""
)
FIRMWARE = "https://github.com/acme/firmware"
# REAL_WORKFLOWS contains tine's own workflows.
REAL_WORKFLOWS = Path(os.environ["TINE_WORKFLOWS"]) / configure.WORKFLOWS


def permissions(text: str, indent: str) -> list[str]:
    """Return the entries of the first `permissions:` block at `indent` in the workflow `text`."""
    lines = text.splitlines()
    start = lines.index(f"{indent}permissions:") + 1
    entries = []
    for line in lines[start:]:
        if not line.startswith(f"{indent}  "):
            break
        if entry := line.partition("#")[0].strip():
            entries.append(entry)
    return entries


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
status = 0
if sys.argv[1:3] == ["auth", "status"]:
    status = 0 if state.get("login", True) else 1
elif sys.argv[1:3] == ["auth", "login"]:
    state["login"] = True
elif sys.argv[1:3] == ["repo", "view"]:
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
sys.exit(status)
"""


class FakeGhTest(unittest.TestCase):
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


class RepositoryInfoTest(FakeGhTest):
    def test_runs_gh_on_the_repository(self) -> None:
        # repository_info() runs gh on the repository from tine.toml, not on the repository of the git
        # remotes. GitHub ignores the case of the name. Check that gh gets the name as written, and that
        # repository_info() returns the name, the default branch and the permission that gh reports.
        self.write_state({"calls": [], "policies": [], "keys": [], "secrets": {}, "permission": "WRITE"})
        info = configure.repository_info(str(self.gh), "O/R", "[github] in tine.toml")
        self.assertEqual(info, ("o/r", "main", "WRITE"))
        self.assertTrue(self.read_state()["calls"][0].startswith("repo view O/R "))

    def test_rejects_a_renamed_repository(self) -> None:
        # gh reports the new name of a renamed repository. Copies that name the old name would skip their
        # jobs. The fake gh reports o/r for o/old. Check that repository_info() fails and prints the new
        # name.
        message = r"\[github\] in tine.toml names the repository o/old, which GitHub calls o/r now"
        with self.assertRaisesRegex(SystemExit, message):
            configure.repository_info(str(self.gh), "o/old", "[github] in tine.toml")


class SetupDeployKeyTest(FakeGhTest):
    def setup(self, rotate: bool = False, permission: str = "ADMIN") -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            configure.setup_deploy_key(str(self.gh), self.directory, "o/r", "main", permission, rotate)

    def test_a_first_run_adds_a_key_and_its_secret(self) -> None:
        # A repository without a deploy key gets a write key, the secret that holds its private key and
        # the branch policy of the environment. Check the key, the secret and the policy.
        self.setup()
        state = self.read_state()
        self.assertEqual(state["keys"], [{"id": 1, "title": configure.TITLE}])
        self.assertEqual(state["secrets"], {configure.SECRET: 1})
        self.assertEqual(state["policies"], [{"name": "main", "type": "branch"}])

    def test_a_second_run_leaves_the_key_alone(self) -> None:
        # A repository that has the key and the secret keeps both. Check that a second run adds no key.
        self.setup()
        self.setup()
        self.assertEqual(self.read_state()["secrets"], {configure.SECRET: 1})

    def test_rotation_replaces_the_key(self) -> None:
        # With `rotate`, a second run adds a new key, stores it in the secret and deletes the old key.
        self.setup()
        self.setup(rotate=True)
        state = self.read_state()
        self.assertEqual(state["keys"], [{"id": 2, "title": configure.TITLE}])
        self.assertEqual(state["secrets"], {configure.SECRET: 2})

    def test_a_failed_rotation_keeps_the_key_that_the_secret_holds(self) -> None:
        # Make `gh secret set` fail during a rotation. Check that the repository still has the key that
        # the secret holds.
        self.setup()
        with mock.patch.dict(os.environ, {"FAKE_GH_FAIL": "secret set"}):
            with self.assertRaises(subprocess.CalledProcessError):
                self.setup(rotate=True)
        state = self.read_state()
        self.assertIn(state["secrets"][configure.SECRET], [key["id"] for key in state["keys"]])

    def test_a_login_without_admin_rights_changes_nothing(self) -> None:
        # Only an admin can create the environment and the deploy key. A gh login with write rights must
        # fail with a message that names the missing rights, before it makes any change on GitHub.
        with self.assertRaises(SystemExit) as raised:
            self.setup(permission="WRITE")
        self.assertIn("needs admin rights on o/r", str(raised.exception))
        self.assertIn("only has write rights", str(raised.exception))
        state = self.read_state()
        self.assertEqual(state["calls"], [])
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
        (self.root / "tine.toml").write_text(CONFIG)

    def write(self, update: bool = False) -> None:
        shutil.copytree(self.sources, self.cell / configure.WORKFLOWS, dirs_exist_ok=True)
        with contextlib.redirect_stderr(io.StringIO()):
            configure.write_project(self.root, self.cell, update)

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

    def test_an_update_writes_the_repository(self) -> None:
        # A project renames its repository, changes the key in tine.toml and runs
        # `tine github update-workflows`. Check that the update writes the new name into the guard of the
        # copy, without gh.
        self.write()
        config = self.root / "tine.toml"
        config.write_text(config.read_text().replace("acme/os", "acme/distro"))
        self.write(update=True)
        text = (self.workflows / "bump.yml").read_text()
        self.assertIn("\nif: github.repository == 'acme/distro'\n", text)

    def test_an_update_fails_without_a_repository(self) -> None:
        # The update can't write the guard of a copy without the repository. Check that the update from
        # `tine bump` fails on a project with a copy and without the key, and that the message names the
        # key.
        self.write()
        (self.root / "tine.toml").write_text(CONFIG.replace('[github]\nrepository = "acme/os"\n', ""))
        message = 'bump.yml needs the repository .* Add repository = "<owner>/<name>" to \\[github\\] in'
        with self.assertRaisesRegex(SystemExit, message):
            self.write(update=True)

    def test_accepts_a_managed_user_account(self) -> None:
        # The names of managed user accounts contain `_`. Check that a copy names such a repository.
        (self.root / "tine.toml").write_text(CONFIG.replace("acme/os", "alice_acme/os"))
        self.write()
        self.assertIn(
            "\nif: github.repository == 'alice_acme/os'\n", (self.workflows / "bump.yml").read_text()
        )

    def test_an_update_without_copies_ignores_github_settings(self) -> None:
        # `tine bump` runs the update when it moves the tine pin, also in a project without copies. Give
        # a project without copies an unknown key in [github] and a bad credentials URL, and check that the
        # update succeeds and writes nothing. A project with a copy still fails on the same settings.
        (self.root / "tine.toml").write_text('[github]\nrepo = "acme/os"\n')
        self.add_credentials({"http://github.com/acme/firmware": "FIRMWARE_TOKEN"})
        self.write(update=True)
        self.assertFalse(self.workflows.exists())
        self.workflows.mkdir(parents=True)
        (self.workflows / "bump.yml").write_text(configure.GENERATED + "old\n")
        with self.assertRaisesRegex(SystemExit, "has unsupported keys: repo"):
            self.write(update=True)

    def test_copies_of_the_real_workflows(self) -> None:
        # Copy tine's real workflows from the output of tine//:workflows into a project. Check that each
        # copy starts with the GENERATED line and uses the actions in the tine cell. Check that the guard
        # of each copy names the project's repository. The guard check fails if tine's workflows lack the
        # guard in the form that write_project() rewrites.
        self.add_catalog("catalog")
        self.sources = REAL_WORKFLOWS
        self.write()
        for name in configure.NAMES:
            text = (self.workflows / f"{name}.yml").read_text()
            self.assertTrue(text.startswith(configure.GENERATED))
            self.assertIn("uses: ./tine/.github/actions/gh-runner-setup ", text)
            self.assertIn("    if: github.repository == 'acme/os'\n", text)
            self.assertNotIn(configure.REPOSITORY, text)

    def test_copies_of_the_real_workflows_grant_write_permissions_to_the_job(self) -> None:
        # OpenSSF Scorecard flags write permissions at the workflow level. Copy tine's real workflows,
        # and check that each copy grants only read permissions at the workflow level. The permissions
        # of a job replace the permissions of the workflow, so check that the job lists every
        # permission that pull_request.py needs.
        self.add_catalog("catalog")
        self.sources = REAL_WORKFLOWS
        self.write()
        for name in configure.NAMES:
            text = (self.workflows / f"{name}.yml").read_text()
            self.assertEqual(permissions(text, ""), ["contents: read"])
            self.assertEqual(
                permissions(text, "    "),
                ["actions: read", "contents: read", "issues: write", "pull-requests: write"],
            )

    def test_rejects_bad_repositories(self) -> None:
        # The repository goes between single quotes in a GitHub expression. Check that write_project()
        # refuses each value below.
        for name in ("systemd", "systemd/systemd/main", "acme/a'b", "acme/${{ github.token }}", "", 1):
            with self.subTest(name=name):
                (self.root / "tine.toml").write_text(f"[github]\nrepository = {json.dumps(name)}\n")
                with self.assertRaisesRegex(SystemExit, "is not owner/name"):
                    self.write()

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
        # In the tine/ layout, write_project() replaces bin/tine with tine/bin/tine in the copy. Check that
        # the replacement leaves a URL that contains bin/tine alone.
        config = self.root / "tine"
        config.mkdir()
        (self.root / "tine.toml").rename(config / "tine.toml")
        self.add_credentials({"https://git.example.org/bin/tine": "TINE_GIT_TOKEN"}, config / "tine.toml")
        self.cell = config / "tine"
        self.write()
        self.assertIn('"https://git.example.org/bin/tine"', self.step()[-2])

    def test_rejects_bad_urls(self) -> None:
        # Each URL goes into a shell command and into a workflow file, and git rewrites every URL that
        # starts with it. Check that write_project() refuses each URL below.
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
        # other than letters, digits and underscores. Check that write_project() refuses each name below.
        for secret in ("1TOKEN", "GITHUB_TOKEN", "github_token", "FIRMWARE-TOKEN", "A B", ""):
            with self.subTest(secret=secret):
                (self.root / "tine.toml").write_text("")
                self.add_credentials({FIRMWARE: secret})
                with self.assertRaisesRegex(SystemExit, "is not a GitHub secret name"):
                    self.write()

    def test_rejects_a_credentials_value_that_is_not_a_table(self) -> None:
        # Write a string in place of the [github.credentials] table, and check that write_project() fails.
        (self.root / "tine.toml").write_text('[github]\ncredentials = "FIRMWARE_TOKEN"\n')
        with self.assertRaisesRegex(SystemExit, r"\[github.credentials\] in .* is not a table"):
            self.write()

    def test_rejects_unknown_keys(self) -> None:
        # A misspelled table name would leave the copies without the step. Check that write_project() fails.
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
        config.mkdir()
        (self.root / "tine.toml").unlink()
        (config / "tine.toml").write_text(
            CONFIG.replace('tine = "tine"\n', 'tine = "tine/tine"\ncatalog = "tine/catalog"\n')
        )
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
        # write_project() rewrites ACTIONS, COMMAND, CREDENTIALS and GUARD in each of tine's workflows.
        # Remove each line from the workflows in turn, and check that write_project() fails and writes no
        # copy.
        for old in (configure.ACTIONS, configure.COMMAND, configure.CREDENTIALS, configure.GUARD):
            with self.subTest(old=old):
                for name in configure.NAMES:
                    (self.sources / f"{name}.yml").write_text(WORKFLOW.replace(old, "x"))
                with self.assertRaisesRegex(SystemExit, f"contains no {re.escape(repr(old))}"):
                    self.write()
                self.assertFalse(self.workflows.exists())


class ConfigureTest(FakeGhTest):
    @override
    def setUp(self) -> None:
        super().setUp()
        # The fake gh works on o/r, so the project names o/r in tine.toml.
        self.root = self.directory / "project"
        self.cell = self.root / "tine"
        self.workflows = self.root / configure.WORKFLOWS
        (self.root / "bin").mkdir(parents=True)
        (self.root / "bin" / "tine").write_text("#!/usr/bin/python3\n")
        (self.root / "tine.toml").write_text(CONFIG.replace("acme/os", "o/r"))
        shutil.copytree(REAL_WORKFLOWS, self.cell / configure.WORKFLOWS)
        self.download = mock.Mock(return_value=self.gh)

    def configure(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            configure.configure(self.root, self.cell, self.download, rotate=False)

    def test_configure(self) -> None:
        # configure runs gh on the repository from tine.toml, copies tine's workflows from the tine cell
        # and sets up the deploy key. Check the gh command, the copy and the deploy key.
        self.configure()
        state = self.read_state()
        self.assertEqual(state["calls"][0], "auth status --active --hostname github.com")
        self.assertTrue(state["calls"][1].startswith("repo view o/r "))
        self.assertIn("    if: github.repository == 'o/r'\n", (self.workflows / "bump.yml").read_text())
        self.assertEqual(state["secrets"], {configure.SECRET: 1})

    def test_configure_asks_for_a_login(self) -> None:
        # The admin who runs configure may never have logged in with gh. Give the fake gh no login, and
        # check that configure runs `gh auth login` for SSH before it runs gh on the repository.
        self.write_state({"calls": [], "policies": [], "keys": [], "secrets": {}, "login": False})
        with mock.patch.object(configure.sys.stdin, "isatty", return_value=True):
            self.configure()
        calls = self.read_state()["calls"]
        login = "auth login --hostname github.com --git-protocol ssh --skip-ssh-key"
        self.assertEqual(calls[:2], ["auth status --active --hostname github.com", login])
        self.assertTrue(calls[2].startswith("repo view o/r "))

    def test_configure_without_a_login_or_a_terminal(self) -> None:
        # Without a terminal, `gh auth login` waits for a device code until the code expires. Give the
        # fake gh no login and configure no terminal, and check that configure fails before it logs in.
        self.write_state({"calls": [], "policies": [], "keys": [], "secrets": {}, "login": False})
        with mock.patch.object(configure.sys.stdin, "isatty", return_value=False):
            with self.assertRaisesRegex(SystemExit, "set GH_TOKEN"):
                self.configure()
        self.assertEqual(self.read_state()["calls"], ["auth status --active --hostname github.com"])

    def test_configure_fails_without_a_repository(self) -> None:
        # Without the repository in tine.toml, configure has no repository to run gh on. Check that it
        # fails, names the tine.toml and runs no gh command.
        (self.root / "tine.toml").write_text(CONFIG.replace('[github]\nrepository = "acme/os"\n', ""))
        message = 'add repository = "<owner>/<name>" to \\[github\\] in .*/project/tine.toml'
        with self.assertRaisesRegex(SystemExit, message):
            self.configure()
        self.assertEqual(self.read_state()["calls"], [])
        self.download.assert_not_called()

    def test_configure_needs_ssh_keygen(self) -> None:
        # configure writes the copies and creates the environment before it runs ssh-keygen. Hide
        # ssh-keygen, and check that configure fails before it downloads gh or writes a copy.
        with mock.patch.object(configure.shutil, "which", return_value=None):
            with self.assertRaisesRegex(SystemExit, "needs ssh-keygen"):
                self.configure()
        self.download.assert_not_called()
        self.assertFalse(self.workflows.exists())

    def test_configure_refuses_a_symlinked_command(self) -> None:
        # A runner checks out no submodules, so a bin/tine that links into the tine checkout points at
        # nothing there. Check that configure refuses such a link and runs no gh command.
        (self.root / "bin" / "tine").unlink()
        (self.root / "bin" / "tine").symlink_to("../tine/bin/tine")
        with self.assertRaisesRegex(SystemExit, "run `tine init --bootstrap`"):
            self.configure()
        self.assertEqual(self.read_state()["calls"], [])


if __name__ == "__main__":
    unittest.main()
