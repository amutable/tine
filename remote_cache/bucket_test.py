# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""The bucket layer and the pointer framing, without a server or a build."""

import socket
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from typing import override

import bucket
import mock_bucket


class TestReader(unittest.TestCase):
    @classmethod
    @override
    def setUpClass(cls) -> None:
        cls.directory = tempfile.TemporaryDirectory()
        cls.served = mock_bucket.Served(Path(cls.directory.name))
        cls.served.broken.add("bundle/broken")
        cls.reader = bucket.Reader(cls.served.url)

    @classmethod
    @override
    def tearDownClass(cls) -> None:
        cls.served.close()
        cls.directory.cleanup()

    def test_a_stored_object_reads_back(self) -> None:
        self.served.put("ac/" + "a" * 64, b"some bytes")
        self.assertEqual(self.reader.get("ac/" + "a" * 64), b"some bytes")
        # Saying who we are is what gets a public R2 bucket to answer at all.
        self.assertEqual(self.served.agents, {bucket.USER_AGENT})

    def test_a_missing_object_is_none(self) -> None:
        self.assertIsNone(self.reader.get("ac/" + "b" * 64))

    def test_a_broken_endpoint_is_not_a_missing_object(self) -> None:
        """The distinction the whole read path rests on: 503 must never read as "not cached"."""
        with self.assertRaises(urllib.error.HTTPError):
            self.reader.get("bundle/broken")
        # And an endpoint that answered, however badly, is asked again.
        self.assertIsNone(self.reader.get("ac/" + "b" * 64))

    def test_an_object_over_the_limit_is_refused_before_it_is_read(self) -> None:
        """The operator chooses the object's size, and every other check runs after the download."""
        self.served.put("bundle/" + "f" * 64, b"x" * 100)
        self.assertEqual(len(self.reader.get("bundle/" + "f" * 64, 100) or b""), 100)
        with self.assertRaisesRegex(ValueError, "over 99 bytes"):
            self.reader.get("bundle/" + "f" * 64, 99)

    def test_an_unreachable_endpoint_is_left_alone_for_a_while(self) -> None:
        """A build has hundreds of lookups, and each must not wait out a timeout on a dead network."""
        reader = bucket.Reader("http://127.0.0.1:1", cooldown=0.2)
        with self.assertRaises(urllib.error.URLError):
            reader.get("ac/" + "c" * 64)
        reader.base_url = self.served.url
        with self.assertRaisesRegex(urllib.error.URLError, "not asked again"):
            reader.get("ac/" + "c" * 64)
        time.sleep(0.2)
        self.assertIsNone(reader.get("ac/" + "c" * 64))


class TestBadServers(unittest.TestCase):
    """A server that fails after it took the request, which urllib does not wrap in `URLError` itself."""

    def serve(self, answer: bytes) -> str:
        """The address of a server that answers every connection with `answer` and hangs up."""
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)

        def run() -> None:
            while True:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                with connection:
                    connection.recv(65536)
                    connection.sendall(answer)

        threading.Thread(target=run, daemon=True).start()
        host, port = listener.getsockname()
        return f"{host}:{port}"

    def test_a_write_that_fails_after_the_request_is_a_url_error(self) -> None:
        """A caller handles one kind of error for every way a write can fail."""
        for what, answer in {"hung up": b"", "not HTTP": b"garbage\r\n\r\n"}.items():
            writer = bucket.S3Writer(self.serve(answer), "bucket", "key", "secret", secure=False)
            with self.subTest(what=what):
                with self.assertRaises(urllib.error.URLError):
                    writer.put("ac/" + "a" * 64, b"data")
                with self.assertRaises(urllib.error.URLError):
                    writer.refresh("bundle/" + "a" * 64)
                with self.assertRaises(urllib.error.URLError):
                    writer.exists("asset/" + "a" * 64)
                with self.assertRaises(urllib.error.URLError):
                    writer.create("asset/" + "a" * 64, b"data")

    def test_a_read_from_a_server_that_does_not_speak_http_is_a_url_error(self) -> None:
        """The same for a read, which already wrapped a server that hangs up."""
        reader = bucket.Reader(f"http://{self.serve(b'garbage\r\n\r\n')}")
        with self.assertRaises(urllib.error.URLError):
            reader.get("ac/" + "d" * 64)
