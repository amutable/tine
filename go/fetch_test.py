# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for the files the Go module fetch stages, and for how it uses the cache shim.

buck test tine//go:test
"""

import contextlib
import http.server
import io
import tempfile
import threading
import unittest
from collections.abc import Generator
from pathlib import Path
from typing import override

import fetch


class TestStage(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.scratch = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="go-fetch-test.", dir="/var/tmp"))
        )
        self.tree = self.scratch / "tree"

    def _spec(self, mod: str, *modules: str, pins: str) -> fetch.Spec:
        for path in [*modules, pins]:
            written = self.scratch / "src" / path
            written.parent.mkdir(parents=True, exist_ok=True)
            written.write_text(path, encoding="utf-8")
        return {
            "mod": mod,
            "module_cache_dir": str(self.scratch / "cache"),
            "modules": {path: str(self.scratch / "src" / path) for path in modules},
            "sum": str(self.scratch / "src" / pins),
            "toolchain": None,
        }

    def _staged(self) -> dict[str, str]:
        return {
            str(path.relative_to(self.tree)): path.read_text(encoding="utf-8")
            for path in self.tree.rglob("*")
            if path.is_file()
        }

    def test_replacements_keep_their_place_beside_the_module(self) -> None:
        spec = self._spec("server/go.mod", "server/go.mod", "api/go.mod", pins="server/go.sum")

        self.assertEqual(fetch.stage(spec, self.tree), self.tree / "server")
        self.assertEqual(
            self._staged(),
            {"api/go.mod": "api/go.mod", "server/go.mod": "server/go.mod", "server/go.sum": "server/go.sum"},
        )

    def test_a_module_at_the_root_of_the_source(self) -> None:
        spec = self._spec("go.mod", "go.mod", "internal/api/go.mod", pins="go.sum")

        self.assertEqual(fetch.stage(spec, self.tree), self.tree)
        self.assertEqual(
            self._staged(),
            {"go.mod": "go.mod", "go.sum": "go.sum", "internal/api/go.mod": "internal/api/go.mod"},
        )


@contextlib.contextmanager
def shim_answering(status: int) -> Generator[tuple[str, dict[str, bytes]]]:
    """A stand-in for the shim's file server that answers every PUT with `status`.

    Yields the URL of `go/` and the bodies it received by request path.
    """
    received: dict[str, bytes] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_PUT(self) -> None:  # noqa: N802 (the name is http.server's)
            received[self.path] = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/go", received
    finally:
        server.shutdown()
        server.server_close()


class TestShim(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.download = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="go-fetch-test.", dir="/var/tmp"))
        )
        # A module cache as `go mod download` leaves it: the three files of a module version, and
        # beside them the files that the shim doesn't serve.
        for path, body in {
            "github.com/!burnt!sushi/toml/@v/v1.3.2.info": b"info",
            "github.com/!burnt!sushi/toml/@v/v1.3.2.mod": b"mod",
            "github.com/!burnt!sushi/toml/@v/v1.3.2.zip": b"zip",
            "github.com/!burnt!sushi/toml/@v/v1.3.2.lock": b"",
            "github.com/!burnt!sushi/toml/@v/v1.3.2.ziphash": b"h1:...",
            "github.com/!burnt!sushi/toml/@v/list": b"v1.3.2\n",
            "sumdb/sum.golang.org/lookup/github.com/!burnt!sushi/toml@v1.3.2": b"",
        }.items():
            (self.download / path).parent.mkdir(parents=True, exist_ok=True)
            (self.download / path).write_bytes(body)

    def test_the_shim_comes_before_the_upstream_proxy(self) -> None:
        # Without a shim, GOPROXY is go's upstream default. With one, the shim comes first, and a
        # `|` makes go move on to the upstream entries after any error from the shim.
        self.assertEqual(fetch.goproxy(None), "https://proxy.golang.org,direct")
        self.assertEqual(
            fetch.goproxy("http://127.0.0.1:4242/token/go"),
            "http://127.0.0.1:4242/token/go|https://proxy.golang.org,direct",
        )

    def test_the_module_files_are_pushed_under_their_proxy_path(self) -> None:
        # After a fetch, the push sends the `.info`, `.mod` and `.zip` files of each module version
        # to the shim, below the `go/` URL, and leaves out go's lock, hash, list and sumdb files.
        # A push after a fetch without the shim asks the shim to replace the bucket's copies.
        for replace, query in ((False, ""), (True, "?replace")):
            with self.subTest(replace=replace), shim_answering(204) as (url, received):
                fetch.push(url, self.download, replace)
            self.assertEqual(
                received,
                {
                    f"/go/github.com/%21burnt%21sushi/toml/%40v/v1.3.2.info{query}": b"info",
                    f"/go/github.com/%21burnt%21sushi/toml/%40v/v1.3.2.mod{query}": b"mod",
                    f"/go/github.com/%21burnt%21sushi/toml/%40v/v1.3.2.zip{query}": b"zip",
                },
            )

    def test_a_reader_shim_gets_one_push_and_no_warning(self) -> None:
        # The shim of a reader refuses with 403. The push stops at the first file, quietly.
        with contextlib.redirect_stderr(io.StringIO()) as said, shim_answering(403) as (url, received):
            fetch.push(url, self.download, False)
        self.assertEqual(len(received), 1)
        self.assertEqual(said.getvalue(), "")

    def test_a_failed_publish_stops_the_push(self) -> None:
        # A shim that can't write to the bucket answers 502, and every other file would wait for
        # the same timeout, so the push stops with a warning.
        with contextlib.redirect_stderr(io.StringIO()) as said, shim_answering(502) as (url, received):
            fetch.push(url, self.download, False)
        self.assertEqual(len(received), 1)
        self.assertIn("could not publish", said.getvalue())

    def test_an_unreachable_shim_does_not_fail_the_fetch(self) -> None:
        # The build has its modules either way, so the push only warns.
        with contextlib.redirect_stderr(io.StringIO()) as said:
            fetch.push("http://127.0.0.1:1/go", self.download, False)
        self.assertIn("failed", said.getvalue())
