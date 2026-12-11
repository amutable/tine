# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Bucket objects over plain HTTP on the loopback, for the actions that download sources to read first.

A `GET` of `<kind>/<path>` below the server's URL, such as `go/<module>/@v/<version>.zip`, returns the
file of that name. `shim.BucketFiles` reads it from the bucket object `archive/<kind>/<path>`. The shim
can't check the file, so the action that reads it checks it.

Every other user on the machine can connect to the port. The URL starts with a random token, and a GET
without the token gets a 404. The actions that read files get the URL in their environment. Another user
can't read the environment of our processes, so they can't read our files.
"""

import hmac
import http.server
import logging
import re
import secrets
import threading
import urllib.parse
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Protocol, override

log = logging.getLogger("fileserver")

# A request holds a whole file in memory, up to the size of the shim's store. The server handles at most
# `REQUESTS` requests at a time, so the files in memory take at most `REQUESTS` times the store size.
REQUESTS = 8

# `_ELEMENT` matches one element of a file name. An element must not start with a dot, which keeps `.` and
# `..` out of the bucket key.
_ELEMENT = re.compile(r"[A-Za-z0-9!@_~+-][A-Za-z0-9!@._~+-]*")


def is_file_name(path: str) -> bool:
    """Whether a request path below the server's URL names a file below a kind, as in `<kind>/<path>`."""
    elements = path.split("/")
    return len(elements) >= 2 and all(_ELEMENT.fullmatch(element) for element in elements)


class Files(Protocol):
    """The bucket objects that the server serves.

    `shim.BucketFiles` implements it outside the tests.
    """

    def get(self, name: str) -> bytes | None: ...


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, files: Files, touch: Callable[[], None], token: str) -> None:
        self.files = files
        self.touch = touch
        self.token = token
        self.requests = threading.BoundedSemaphore(REQUESTS)
        super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(http.server.BaseHTTPRequestHandler):
    # Keep-alive, so that a client reads hundreds of files over one connection.
    protocol_version = "HTTP/1.1"
    # A connection may wait 60 seconds for the next request. Without a timeout,
    # every idle connection keeps a thread for as long as the shim runs.
    timeout = 60

    @property
    def _files(self) -> _Server:
        assert isinstance(self.server, _Server)
        return self.server

    def _name(self) -> str | None:
        """The name of the file that the request names, or None without the token or for a bad name.

        The shim stops after a time without requests. A request without the token doesn't count as one,
        so that another user can't keep our shim running.
        """
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        token, _, name = path.removeprefix("/").partition("/")
        # `compare_digest` takes the same time for every wrong token, so the time of an answer doesn't
        # tell another user how much of the token they guessed.
        if not hmac.compare_digest(token.encode(), self._files.token.encode()) or not is_file_name(name):
            return None
        self._files.touch()
        return name

    def do_GET(self) -> None:  # noqa: N802 (the name is http.server's)
        name = self._name()
        if name is None:
            # A request without the token must not take one of the `REQUESTS` slots. Another user could
            # otherwise hold every slot and stall our downloads.
            self._empty(404)
            return
        with self._files.requests:
            data = self._files.files.get(name)
            if data is None:
                self._empty(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def _empty(self, code: int) -> None:
        """A response without a body, which keeps the connection usable for the next request."""
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    @override
    def log_message(self, format: str, *args: object) -> None:
        log.debug(format, *args)


@contextmanager
def serving(files: Files, touch: Callable[[], None]) -> Generator[str]:
    """Serve `files` on a free loopback port for as long as the block runs, and yield the URL.

    The kernel picks the port. `tine` reads the URL from the shim's status report, so that nothing
    has to be configured for it.
    """
    token = secrets.token_urlsafe(16)
    server = _Server(files, touch, token)
    thread = threading.Thread(target=server.serve_forever, args=(0.5,), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/{token}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
