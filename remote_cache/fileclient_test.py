# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""How the client of the file server reads and pushes files."""

import contextlib
import http.server
import io
import os
import threading
import unittest
from collections.abc import Generator
from typing import override
from unittest import mock

import fileclient
import fileserver


class Files:
    """Files that contain `a-file` and accept a body of up to 64 MiB."""

    def __init__(self, publishing: bool) -> None:
        self.max_bytes = 64 << 20
        self.publishing = publishing
        self.pushed: list[str] = []

    def get(self, name: str) -> bytes | None:
        return b"a file" if name == "test/a-file" else None

    def push(self, name: str, data: bytes, replace: bool) -> None:
        self.pushed.append(name)


@contextlib.contextmanager
def proxy() -> Generator[list[str]]:
    """An HTTP proxy that answers 502 and records the URL of every request it gets."""
    seen: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 (the name is http.server's)
            seen.append(self.path)
            self.send_error(502)

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        with mock.patch.dict(
            os.environ, {"http_proxy": f"http://127.0.0.1:{server.server_port}", "no_proxy": ""}
        ):
            yield seen
    finally:
        server.shutdown()
        server.server_close()


class TestConnection(unittest.TestCase):
    def connect(self, files: Files) -> fileclient.Connection:
        url = self.enterContext(fileserver.serving(files, lambda: None))
        return self.enterContext(fileclient.Connection(f"{url}/test", "test"))

    def test_a_proxy_never_sees_a_request(self) -> None:
        # The URL contains the shim's token. The client reads the file from the shim directly even when the
        # environment names a proxy, and the proxy gets no request.
        with proxy() as seen:
            connection = self.connect(Files(publishing=True))
            self.assertEqual(connection.get("a-file"), b"a file")
        self.assertEqual(seen, [])

    def test_a_missing_file_is_none_without_a_warning(self) -> None:
        # The shim answers 404 for a file that the bucket doesn't contain, and the client reports nothing.
        connection = self.connect(Files(publishing=True))
        with contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertIsNone(connection.get("another-file"))
        self.assertEqual(said.getvalue(), "")

    def test_a_reader_refuses_a_large_file_without_a_warning(self) -> None:
        # The shim of a reader answers 403 before it reads the body. The client is still sending a body of
        # 32 MiB then, and gets the answer instead of a broken pipe, so it stops quietly.
        files = Files(publishing=False)
        connection = self.connect(files)
        with contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertFalse(connection.push("a-file", b"x" * (32 << 20), replace=False))
        self.assertEqual(said.getvalue(), "")
        self.assertEqual(files.pushed, [])

    def test_an_unreachable_shim_is_reported_once(self) -> None:
        # A shim that is gone fails every request. The client warns about the first failure, and the
        # caller stops asking once `reachable` is False.
        with fileclient.Connection("http://127.0.0.1:1/test", "test") as connection:
            with contextlib.redirect_stderr(io.StringIO()) as said:
                self.assertIsNone(connection.get("a-file"))
            self.assertIn("reading from the cache shim failed", said.getvalue())
            self.assertFalse(connection.reachable)


if __name__ == "__main__":
    unittest.main()
