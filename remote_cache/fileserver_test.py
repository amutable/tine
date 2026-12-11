# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""The request paths the file server serves, and how it answers requests over HTTP."""

import contextlib
import http.client
import threading
import unittest
import urllib.parse
from collections.abc import Generator
from unittest import mock

import fileserver

FILE = "test/a-file"


class TestFileName(unittest.TestCase):
    def test_a_file_below_a_kind_is_served(self) -> None:
        # The server serves a file below a kind, with the characters of module paths, versions and hashes.
        for path in (
            FILE,
            "go/github.com/!burnt!sushi/toml/@v/v1.4.0-0.2023+incompatible.zip",
            "git/0a1b.pack",
        ):
            with self.subTest(path=path):
                self.assertTrue(fileserver.is_file_name(path))

    def test_other_paths_are_not_served(self) -> None:
        # The server refuses a path without a kind, with an empty element or with an element that starts
        # with a dot. A `..` would otherwise name an object outside `archive/` in the bucket.
        for path in (
            "a-file",
            "test",
            "test/",
            "/test/a-file",
            "test//a-file",
            "test/../ac",
            "test/.a-file",
        ):
            with self.subTest(path=path):
                self.assertFalse(fileserver.is_file_name(path))


class Stub:
    """Files that contain one file.

    A read waits for `release` after a test clears it, and counts the reads in `started`.
    """

    def __init__(self) -> None:
        self.release = threading.Event()
        self.release.set()
        self.started = threading.Semaphore(0)

    def get(self, name: str) -> bytes | None:
        self.started.release()
        self.release.wait()
        return b"a file" if name == FILE else None


class TestServing(unittest.TestCase):
    def serve(self, files: Stub) -> None:
        self.touches = 0

        def touch() -> None:
            self.touches += 1

        url = urllib.parse.urlsplit(self.enterContext(fileserver.serving(files, touch)))
        self.address = (url.hostname or "", url.port or 0)
        self.prefix = url.path
        self.connection = http.client.HTTPConnection(*self.address, timeout=30)
        self.addCleanup(self.connection.close)

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        connection: http.client.HTTPConnection | None = None,
    ) -> int:
        connection = connection or self.connection
        connection.request(method, path, body=body)
        with connection.getresponse() as response:
            response.read()
        return response.status

    def send(self, statuses: list[int], method: str, body: bytes | None = None) -> threading.Thread:
        """Send a request for `FILE` in a thread, over a connection of its own.

        The thread adds the status of the answer to `statuses`.
        """

        def run() -> None:
            with contextlib.closing(http.client.HTTPConnection(*self.address, timeout=30)) as connection:
                statuses.append(self.request(method, f"{self.prefix}/{FILE}", body, connection))

        thread = threading.Thread(target=run)
        thread.start()
        return thread

    @contextlib.contextmanager
    def holding_the_slot(self) -> Generator[list[int]]:
        """Hold a first GET in the only slot, and send a second GET, which has to wait for the slot.

        The block runs while the first GET holds the slot. Once the block ends, both GETs finish, and the
        yielded list contains their statuses.
        """
        self.enterContext(mock.patch.object(fileserver, "REQUESTS", 1))
        files = Stub()
        files.release.clear()
        self.serve(files)
        statuses: list[int] = []
        threads = [self.send(statuses, "GET")]
        try:
            self.assertTrue(files.started.acquire(timeout=30))
            threads.append(self.send(statuses, "GET"))
            self.assertFalse(files.started.acquire(timeout=0.5))
            yield statuses
        finally:
            # Without the release, a failed assertion would leave both requests waiting for the 30 second
            # timeout of their connections.
            files.release.set()
            for thread in threads:
                thread.join()

    def test_a_request_without_the_token_is_a_404(self) -> None:
        # Another user can connect to the port, but doesn't know the token. The server answers a GET
        # of a valid path without the token with a 404, and only the GET with the token keeps the shim
        # running.
        self.serve(Stub())
        self.assertEqual(self.request("GET", f"{self.prefix}/{FILE}"), 200)
        self.assertEqual(self.request("GET", f"/{FILE}"), 404)
        self.assertEqual(self.request("GET", f"/{self.prefix[2:]}/{FILE}"), 404)
        self.assertEqual(self.touches, 1)

    def test_a_get_over_the_limit_waits(self) -> None:
        # A request holds a whole file in memory, so the server handles at most `REQUESTS` requests at a
        # time. Allow one request, hold the read of a first GET, and check that a second GET doesn't start
        # its read before the first GET finishes. Both GETs return the file in the end.
        with self.holding_the_slot() as statuses:
            # A request without the token takes no slot, so it gets its 404 while the slot is held.
            self.assertEqual(self.request("GET", f"/{FILE}"), 404)
        self.assertEqual(statuses, [200, 200])
