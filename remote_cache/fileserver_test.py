# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""The request paths the file server serves, and how it answers requests over HTTP."""

import contextlib
import http.client
import socket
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
    """Files that contain one file and record what is pushed.

    A read or a push waits for `release` after a test clears it, and counts the reads and pushes in
    `started`.
    """

    def __init__(self, publishing: bool = True) -> None:
        self.max_bytes = 100
        self.publishing = publishing
        self.pushed: dict[str, tuple[bytes, bool]] = {}
        self.release = threading.Event()
        self.release.set()
        self.started = threading.Semaphore(0)

    def get(self, name: str) -> bytes | None:
        self.started.release()
        self.release.wait()
        return b"a file" if name == FILE else None

    def push(self, name: str, data: bytes, replace: bool) -> None:
        self.started.release()
        self.release.wait()
        self.pushed[name] = (data, replace)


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
    def holding_the_slot(self, method: str, body: bytes | None = None) -> Generator[list[int]]:
        """Hold a request with `method` in the only slot, and send a GET that has to wait for the slot.

        The block runs while the first request holds the slot. Once the block ends, both requests finish,
        and the yielded list contains their statuses.
        """
        self.enterContext(mock.patch.object(fileserver, "REQUESTS", 1))
        files = Stub()
        files.release.clear()
        self.serve(files)
        statuses: list[int] = []
        threads = [self.send(statuses, method, body)]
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
        # and a PUT of a valid path without the token with a 404 and pushes nothing. Only the GET with
        # the token keeps the shim running.
        files = Stub()
        self.serve(files)
        self.assertEqual(self.request("GET", f"{self.prefix}/{FILE}"), 200)
        self.assertEqual(self.request("GET", f"/{FILE}"), 404)
        self.assertEqual(self.request("GET", f"/{self.prefix[2:]}/{FILE}"), 404)
        self.assertEqual(self.request("PUT", f"/{FILE}", b"something"), 404)
        self.assertEqual(files.pushed, {})
        self.assertEqual(self.touches, 1)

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

    def test_a_refused_push_keeps_the_connection(self) -> None:
        # A client pushes many files over one connection, so a refused file must not stop the files after
        # it. Push a file over the size limit and a file without the token, then a file that the server
        # accepts, over the same connection.
        files = Stub()
        self.serve(files)
        self.assertEqual(self.request("PUT", f"{self.prefix}/{FILE}", b"x" * 101), 413)
        self.assertEqual(self.request("PUT", f"/{FILE}", b"x" * 101), 404)
        self.assertEqual(self.request("PUT", f"{self.prefix}/{FILE}?replace", b"a file"), 204)
        self.assertEqual(files.pushed, {FILE: (b"a file", True)})

    def test_a_get_over_the_limit_waits(self) -> None:
        # A request holds a whole file in memory, so the server handles at most `REQUESTS` requests at a
        # time. Allow one request, hold the read of a first GET, and check that a second GET doesn't start
        # its read before the first GET finishes. Both GETs return the file in the end.
        with self.holding_the_slot("GET") as statuses:
            # A request without the token takes no slot, so it gets its 404 while the slot is held.
            self.assertEqual(self.request("GET", f"/{FILE}"), 404)
        self.assertEqual(statuses, [200, 200])

    def test_a_push_counts_toward_the_limit(self) -> None:
        # A push holds the whole file in memory, like a GET. Allow one request, hold a push, and check that
        # a GET doesn't start its read before the push finishes.
        with self.holding_the_slot("PUT", b"a file") as statuses:
            pass
        self.assertEqual(sorted(statuses), [200, 204])
