# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for the pull requests that tine's workflows open.

buck test tine//github:pull-request-test
"""

import unittest
from unittest import mock

import pull_request


class EnsureLabel(unittest.TestCase):
    def test_creates_a_label_that_only_the_search_matches(self) -> None:
        # `gh label list --search bot-refresh-catalog` also lists labels whose description contains
        # "catalog".
        # Check that ensure_label() creates the label unless the search lists its exact name.
        for names, created in (("dependencies\nbot-bump", True), ("bot-refresh-catalog", False)):
            with self.subTest(names=names), mock.patch.object(pull_request, "gh", return_value=names) as gh:
                pull_request.ensure_label("bot-refresh-catalog", "automatic catalog refreshes")
                self.assertEqual(
                    any(call.args[:2] == ("label", "create") for call in gh.call_args_list), created
                )


if __name__ == "__main__":
    unittest.main()
