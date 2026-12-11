# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Bucket objects over plain HTTP on the loopback, for the actions that download sources to read first.

A `GET` of `<prefix>/<path>` below the server's URL returns the bucket object of that name. `PREFIXES`
lists the prefixes, and the server answers 404 for every path that it doesn't serve.

Every other user on the machine can connect to the port. The URL starts with a random token. `tine`
passes the URL to the actions in their environment, and a request without the token gets a 404. Another
user can't read the environment of our processes, so they can't read our files.
"""

import http.server
import logging
import secrets
import threading
import urllib.parse
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Protocol, override

log = logging.getLogger("fileserver")

# `PREFIXES` maps each prefix that the server serves to the function that checks a path below it. The
# bucket's age rule must leave every prefix out.
PREFIXES: dict[str, Callable[[str], str | None]] = {}


def bucket_key(path: str) -> str | None:
    """The bucket key that a request path below the server's URL names, or None."""
    prefix, _, rest = path.partition("/")
    check = PREFIXES.get(prefix)
    if check is None or check(rest) is None:
        return None
    return path


class Files(Protocol):
    """The bucket objects that the server serves.

    `shim.BucketFiles` implements it outside the tests.
    """

    def get(self, key: str) -> bytes | None: ...


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, files: Files, touch: Callable[[], None], prefix: str) -> None:
        self.files = files
        self.touch = touch
        self.prefix = prefix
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

    def _key(self) -> str | None:
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if not path.startswith(self._files.prefix):
            return None
        return bucket_key(path.removeprefix(self._files.prefix))

    def do_GET(self) -> None:  # noqa: N802 (the name is http.server's)
        self._files.touch()
        key = self._key()
        data = self._files.files.get(key) if key is not None else None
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
    server = _Server(files, touch, f"/{token}/")
    thread = threading.Thread(target=server.serve_forever, args=(0.5,), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/{token}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
