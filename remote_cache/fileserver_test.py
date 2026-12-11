# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""The request paths the file server serves, and how it answers requests over HTTP."""

import http.client
import re
import unittest
import urllib.parse
from typing import override
from unittest import mock

import fileserver

# `FILE` is a file below a prefix that only the tests serve.
FILE = "test/a-file"


def plain_name(path: str) -> str | None:
    """Accept one plain file name below the tests' prefix."""
    return path if re.fullmatch(r"[a-z-]+", path) else None


class TestBucketKey(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.enterContext(mock.patch.dict(fileserver.PREFIXES, {"test": plain_name}))

    def test_a_path_that_the_prefix_accepts_is_the_bucket_key(self) -> None:
        """The request path below the server's URL is the bucket key."""
        self.assertEqual(fileserver.bucket_key(FILE), FILE)

    def test_other_paths_are_not_served(self) -> None:
        """The server serves only the prefixes in `PREFIXES`, and only the paths that their check accepts."""
        for path in ("ac/a-file", "asset/a-file", "a-file", "test", "test/", "/test/a-file", "test/../ac"):
            with self.subTest(path=path):
                self.assertIsNone(fileserver.bucket_key(path))


class Stub:
    """Files that contain one file."""

    def get(self, key: str) -> bytes | None:
        return b"a file" if key == FILE else None


class TestServing(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.enterContext(mock.patch.dict(fileserver.PREFIXES, {"test": plain_name}))

    def serve(self, files: Stub) -> None:
        url = urllib.parse.urlsplit(self.enterContext(fileserver.serving(files, lambda: None)))
        self.address = (url.hostname or "", url.port or 0)
        self.prefix = url.path
        self.connection = http.client.HTTPConnection(*self.address, timeout=30)
        self.addCleanup(self.connection.close)

    def request(self, method: str, path: str, body: bytes | None = None) -> int:
        self.connection.request(method, path, body=body)
        with self.connection.getresponse() as response:
            response.read()
        return response.status

    def test_a_request_without_the_token_is_a_404(self) -> None:
        # Another user can connect to the port, but doesn't know the token. The server answers a GET
        # of a valid path without the token with a 404.
        self.serve(Stub())
        self.assertEqual(self.request("GET", f"{self.prefix}/{FILE}"), 200)
        self.assertEqual(self.request("GET", f"/{FILE}"), 404)
