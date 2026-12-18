# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for the pull requests that tine's workflows open.

buck test tine//github:pull-request-test
"""

import os
import subprocess
import unittest
from unittest import mock

import pull_request


class RunEach(unittest.TestCase):
    def test_runs_every_change_from_the_checked_out_commit(self) -> None:
        # run_each() must make every change, even after a change fails, a gh command raises or start_ci()
        # gives up, and reset the checkout to the commit that the workflow checked out before the next
        # change. The run fails with the status of the first change that failed.
        calls: list[tuple[str, ...]] = []

        def git(*args: str) -> str:
            calls.append(("git", *args))
            return "start" if args == ("rev-parse", "HEAD") else ""

        def change(name: str, *_: object) -> tuple[int, str | None, bool]:
            calls.append(("change", name))
            if name == "update-go":
                raise subprocess.CalledProcessError(1, "gh")
            if name == "update-docs":
                raise SystemExit("pull_request: no pull_request run for abc after 5 minutes")
            return (3, None, False) if name == "update-lint" else (0, "7", False)

        environment = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "acme/os"}
        with (
            mock.patch.dict(os.environ, environment),
            mock.patch.object(pull_request, "git", side_effect=git),
            mock.patch.object(pull_request, "change", side_effect=change),
            self.assertRaises(SystemExit) as raised,
        ):
            changes = [
                ("update-lint", "bin/tine update lint --commit"),
                ("update-go", "bin/tine update go --commit"),
                ("update-docs", "bin/tine update docs --commit"),
                ("update-other", "true"),
            ]
            pull_request.run_each(changes, "automatic pin updates", "gh")
        self.assertEqual(raised.exception.code, 3)
        reset = [("git", "reset", "--hard", "start")]
        self.assertEqual(
            calls,
            [
                ("git", "rev-parse", "HEAD"),
                ("change", "update-lint"),
                *reset,
                ("change", "update-go"),
                *reset,
                ("change", "update-docs"),
                *reset,
                ("change", "update-other"),
                *reset,
            ],
        )


class EnsureLabel(unittest.TestCase):
    def test_creates_a_label_that_only_the_search_matches(self) -> None:
        # `gh label list --search bot-update-lint` also lists labels whose description contains "update".
        # Check that ensure_label() creates the label unless the search lists its exact name.
        for names, created in (("dependencies\nbot-update-other", True), ("bot-update-lint", False)):
            with self.subTest(names=names), mock.patch.object(pull_request, "gh", return_value=names) as gh:
                pull_request.ensure_label("bot-update-lint", "automatic pin updates")
                self.assertEqual(
                    any(call.args[:2] == ("label", "create") for call in gh.call_args_list), created
                )


class Change(unittest.TestCase):
    def test_returns_the_status_without_a_pull_request(self) -> None:
        # change() must skip a blocked label, open a failure issue for a command that fails without a
        # commit, and return the status of the command instead of raising.
        with (
            mock.patch.object(pull_request, "ensure_label"),
            mock.patch.object(pull_request, "blocked", return_value=True),
        ):
            self.assertEqual(
                pull_request.change("update-lint", "", "false", "", "acme/os"), (0, None, False)
            )
        with (
            mock.patch.object(pull_request, "ensure_label"),
            mock.patch.object(pull_request, "blocked", return_value=False),
            mock.patch.object(pull_request, "commit_change", return_value=(None, 2)),
            mock.patch.object(pull_request, "report_failure", return_value="#5") as report,
        ):
            self.assertEqual(
                pull_request.change("update-lint", "", "false", "", "acme/os"), (2, None, False)
            )
        report.assert_called_once_with("update-lint", "bot-update-lint", "acme/os")


if __name__ == "__main__":
    unittest.main()
