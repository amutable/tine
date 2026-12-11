# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""The request paths the file server serves, and how it answers requests over HTTP."""

import http.client
import re
import socket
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
    """Files that contain one file and record what is pushed."""

    def __init__(self, publishing: bool = True) -> None:
        self.max_bytes = 100
        self.publishing = publishing
        self.pushed: dict[str, tuple[bytes, bool]] = {}

    def get(self, key: str) -> bytes | None:
        return b"a file" if key == FILE else None

    def push(self, key: str, data: bytes, replace: bool) -> None:
        self.pushed[key] = (data, replace)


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
        # Another user can connect to the port, but doesn't know the token. The server refuses a GET
        # and a PUT of a valid path without the token, and pushes nothing.
        files = Stub()
        self.serve(files)
        self.assertEqual(self.request("GET", f"{self.prefix}/{FILE}"), 200)
        self.assertEqual(self.request("GET", f"/{FILE}"), 404)
        self.assertEqual(self.request("PUT", f"/{FILE}", b"something"), 400)
        self.assertEqual(files.pushed, {})

    def test_a_truncated_body_is_never_pushed(self) -> None:
        # A client that dies partway through a PUT leaves a short body. The server must not hand it on,
        # or the bucket would keep a truncated file for good.
        files = Stub()
        self.serve(files)
        with socket.create_connection(self.address) as client:
            client.sendall(
                f"PUT {self.prefix}/{FILE} HTTP/1.1\r\nHost: x\r\nContent-Length: 50\r\n\r\n".encode()
                + b"x" * 10
            )
            client.shutdown(socket.SHUT_WR)
            self.assertEqual(client.recv(1024), b"")
        self.assertEqual(files.pushed, {})

    def test_a_shim_that_does_not_publish_refuses_before_the_body(self) -> None:
        # A reader's server answers 403 without waiting for a body it would throw away.
        self.serve(Stub(publishing=False))
        with socket.create_connection(self.address, timeout=30) as client:
            client.sendall(
                f"PUT {self.prefix}/{FILE} HTTP/1.1\r\nHost: x\r\nContent-Length: 90\r\n\r\n".encode()
            )
            self.assertTrue(client.recv(1024).startswith(b"HTTP/1.1 403"))

    def test_a_body_over_the_limit_is_refused_and_the_connection_kept(self) -> None:
        # `go_fetch` pushes over one connection, so a refused file must not stop the files after it.
        files = Stub()
        self.serve(files)
        self.assertEqual(self.request("PUT", f"{self.prefix}/{FILE}", b"x" * 101), 413)
        self.assertEqual(self.request("PUT", f"{self.prefix}/{FILE}?replace", b"a file"), 204)
        self.assertEqual(files.pushed, {FILE: (b"a file", True)})
