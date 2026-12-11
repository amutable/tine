# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Bucket objects over plain HTTP on the loopback, for the actions that download sources to read first.

A `GET` of `<prefix>/<path>` below the server's URL returns the bucket object of that name. `PREFIXES`
lists the prefixes, and the server answers 404 for every path that it doesn't serve. A `PUT` of the same
path gives the shim a file that the action verified. The shim publishes the file to the bucket.

`go_fetch` puts `<URL>/go` first in GOPROXY. go asks each GOPROXY entry in turn for
`<module>/@v/<version>.info`, `.mod` and `.zip`. Module paths and versions arrive in the proxy protocol's
escaped form, an uppercase letter written as `!` and its lowercase. They stay in that form: it is also
how they are named in the bucket.

Every other user on the machine can connect to the port. The URL starts with a random token. `tine`
passes the URL to the actions in their environment, and a request without the token gets a 404. Another
user can't read the environment of our processes, so they can't read our files or publish files of their
own.
"""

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

# A `PUT` with the query `REPLACE` replaces the bucket's copy of a file when its bytes differ.
REPLACE = "replace"

# The server reads a refused body `CHUNK` bytes at a time, so that a large body doesn't fill memory.
CHUNK = 1 << 20

EXTENSIONS = frozenset({"info", "mod", "zip"})

# `_ELEMENT` matches one element of an escaped module path. go refuses an element that starts with a
# dot. The pattern refuses it too, which keeps `.` and `..` out of the bucket key.
_ELEMENT = re.compile(r"[a-z0-9!_~+-][a-z0-9!._~+-]*")
# `_VERSION` matches an escaped semantic version, including pseudo-versions and `+incompatible`.
_VERSION = re.compile(r"v[a-z0-9!._+-]+")


def module_file(path: str) -> str | None:
    """The `<module>/@v/<version>.<extension>` that a request path below `go/` names, or None.

    None for `@v/list`, `@latest` and anything else that is not one of the three files of one
    module version. `go mod download` of the versions that go.sum pins never asks for those.
    """
    module, separator, name = path.partition("/@v/")
    version, _, extension = name.rpartition(".")
    if not separator or extension not in EXTENSIONS or not _VERSION.fullmatch(version):
        return None
    if not all(_ELEMENT.fullmatch(element) for element in module.split("/")):
        return None
    return path


# `PREFIXES` maps each prefix that the server serves to the function that checks a path below it. The
# bucket's age rule must leave every prefix out.
PREFIXES: dict[str, Callable[[str], str | None]] = {"go": module_file}


def bucket_key(path: str) -> str | None:
    """The bucket key that a request path below the server's URL names, or None."""
    prefix, _, rest = path.partition("/")
    check = PREFIXES.get(prefix)
    if check is None or check(rest) is None:
        return None
    return path


class Files(Protocol):
    """The bucket objects that the server serves and publishes.

    `shim.BucketFiles` implements it outside the tests.
    """

    max_bytes: int
    # `publishing` is False when `push` can't publish. The server then refuses a `PUT` before it reads the
    # body.
    publishing: bool

    def get(self, key: str) -> bytes | None: ...

    def push(self, key: str, data: bytes, replace: bool) -> None:
        """Publish a file. An exception means that publishing failed."""
        ...


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, files: Files, touch: Callable[[], None], prefix: str) -> None:
        self.files = files
        self.touch = touch
        self.prefix = prefix
        super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(http.server.BaseHTTPRequestHandler):
    # Keep-alive, so that a client reads or pushes hundreds of files over one connection.
    protocol_version = "HTTP/1.1"
    # A connection may wait 60 seconds for the next request or the rest of a body. Without a timeout,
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

    def do_PUT(self) -> None:  # noqa: N802
        self._files.touch()
        key = self._key()
        if key is None:
            self._refuse(400, "not a file that the server serves")
            return
        if not self._files.files.publishing:
            self._refuse(403, "this cache shim does not publish")
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self.send_error(411)
            return
        if length < 0:
            self.send_error(400, "negative Content-Length")
            return
        if length > self._files.files.max_bytes:
            # The server reads and drops the body, so that the client can push the next file over the same
            # connection.
            self._drain(length)
            self._empty(413)
            return
        data = self.rfile.read(length)
        if len(data) != length:
            # The client went away partway through the body. Nothing answers, and a truncated file
            # must never reach the bucket.
            log.error("push %s: %d of %d bytes arrived", key, len(data), length)
            self.close_connection = True
            return
        try:
            self._files.files.push(key, data, urllib.parse.urlsplit(self.path).query == REPLACE)
        except Exception:
            log.exception("push %s", key)
            self.send_error(502)
            return
        self._empty(204)

    def _drain(self, length: int) -> None:
        """Read and drop `length` bytes of the body, `CHUNK` bytes at a time."""
        while length > 0 and (chunk := self.rfile.read(min(CHUNK, length))):
            length -= len(chunk)

    def _refuse(self, code: int, message: str) -> None:
        """Answer a `PUT` before its body, then read and drop a body of at most `max_bytes`.

        The server closes the connection after the answer. A client that is still sending the body when the
        connection closes with the body unread gets a broken pipe instead of the answer.
        """
        self.send_error(code, message)
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return
        if 0 <= length <= self._files.files.max_bytes:
            self._drain(length)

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
