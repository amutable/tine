# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for the files the Go module fetch stages and leaves, and for how it uses the cache shim.

buck test tine//go:test
"""

import base64
import contextlib
import hashlib
import http.server
import io
import tempfile
import threading
import unittest
import urllib.parse
import zipfile
from collections.abc import Generator
from pathlib import Path
from typing import override
from unittest import mock

import fetch

# The go.mod of rsc.io/quote v1.5.2, and the h1: hash that a go.sum pins for it.
QUOTE_MOD = b'module "rsc.io/quote"\n\nrequire "rsc.io/sampler" v1.3.0\n'
QUOTE_MOD_HASH = "h1:LzX7hefJvL54yjefDEDHNONDjII0t9xZLPXsUe+TKr0="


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


class TestNormalize(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.cache = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="go-fetch-test.", dir="/var/tmp"))
        )
        self.versions = self.cache / "cache/download/github.com/!burnt!sushi/toml/@v"
        self.versions.mkdir(parents=True)

    def test_an_info_file_contains_only_its_version(self) -> None:
        # go stores a `.info` file as the source served it, with fields that differ between sources. Write
        # `.info` files with a commit time and a VCS origin, one of them for an escaped version with
        # uppercase letters, and check that only the unescaped version is left. `.mod` files stay as they
        # are.
        served = '{"Version":"v1.3.2","Time":"2023-06-08T06:13:44Z","Origin":{"VCS":"git"}}'
        (self.versions / "v1.3.2.info").write_text(served, encoding="utf-8")
        (self.versions / "v1.4.0-!r!c1.info").write_text('{"Version":"v1.4.0-RC1"}\n', encoding="utf-8")
        (self.versions / "v1.3.2.mod").write_text(served, encoding="utf-8")

        fetch.normalize(self.cache)

        self.assertEqual((self.versions / "v1.3.2.info").read_text(encoding="utf-8"), '{"Version":"v1.3.2"}')
        self.assertEqual(
            (self.versions / "v1.4.0-!r!c1.info").read_text(encoding="utf-8"), '{"Version":"v1.4.0-RC1"}'
        )
        self.assertEqual((self.versions / "v1.3.2.mod").read_text(encoding="utf-8"), served)

    def test_repository_clones_and_checksum_tiles_are_removed(self) -> None:
        # A module that go fetches from its repository leaves a clone below `cache/vcs`, and a lookup in
        # the checksum database leaves tiles below `cache/download/sumdb`. Create both, and check that
        # they are gone while the module files stay.
        clone = self.cache / "cache/vcs/0123abcd"
        clone.mkdir(parents=True)
        (clone / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        tile = self.cache / "cache/download/sumdb/sum.golang.org/tile/8/0/000"
        tile.parent.mkdir(parents=True)
        tile.write_bytes(b"a tile")
        (self.versions / "v1.3.2.mod").write_text("module github.com/BurntSushi/toml\n", encoding="utf-8")

        fetch.normalize(self.cache)

        self.assertFalse((self.cache / "cache/vcs").exists())
        self.assertFalse((self.cache / "cache/download/sumdb").exists())
        self.assertTrue((self.versions / "v1.3.2.mod").is_file())


def a_zip(*files: tuple[str, bytes]) -> bytes:
    """A zip that contains `files`, given as pairs of a name and a content."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files:
            archive.writestr(name, content)
    return buffer.getvalue()


def expected_hash(*files: tuple[str, bytes]) -> str:
    """The h1: hash of `files` as the test of dirhash.Hash1 in golang.org/x/mod spells it out."""
    lines = "".join(f"{hashlib.sha256(content).hexdigest()}  {name}\n" for name, content in sorted(files))
    return "h1:" + base64.b64encode(hashlib.sha256(lines.encode()).digest()).decode()


class TestPins(unittest.TestCase):
    def test_go_sum_lines_pin_a_mod_or_a_zip(self) -> None:
        # A go.sum line with `/go.mod` after the version pins the go.mod file, and a line without it pins
        # the zip. The path of each file escapes the uppercase letters of the module path and the version.
        with tempfile.NamedTemporaryFile("w", dir="/var/tmp", suffix=".sum") as go_sum:
            go_sum.write(
                "github.com/BurntSushi/toml v1.4.0-RC1 h1:zip=\n"
                "github.com/BurntSushi/toml v1.4.0-RC1/go.mod h1:mod=\n"
                "\n"
                "an unrelated line\n"
            )
            go_sum.flush()
            found = fetch.pins(Path(go_sum.name))

        self.assertEqual(
            found,
            [
                fetch.Pin("github.com/BurntSushi/toml", "v1.4.0-RC1", ".zip", "h1:zip="),
                fetch.Pin("github.com/BurntSushi/toml", "v1.4.0-RC1", ".mod", "h1:mod="),
            ],
        )
        self.assertEqual(found[0].path, "github.com/!burnt!sushi/toml/@v/v1.4.0-!r!c1.zip")


class TestHashes(unittest.TestCase):
    def test_a_go_mod_file_matches_its_go_sum_hash(self) -> None:
        # The h1: hash of a go.mod file is the dirhash of one file named `go.mod`. Check it against the
        # hash that a real go.sum pins for rsc.io/quote v1.5.2.
        self.assertEqual(fetch.mod_hash(QUOTE_MOD), QUOTE_MOD_HASH)

    def test_a_zip_hash_covers_the_name_and_the_content_of_each_file(self) -> None:
        # The h1: hash of a zip is the dirhash of its files, sorted by name. Check a zip with two files
        # against the hash that the test of dirhash.Hash1 computes, and check that another content or name
        # changes the hash.
        files = (("m@v1.0.0/xyz", b"data for xyz"), ("m@v1.0.0/abc", b"data for abc"))
        self.assertEqual(fetch.zip_hash(a_zip(*files)), expected_hash(*files))
        self.assertNotEqual(
            fetch.zip_hash(a_zip(files[0], ("m@v1.0.0/abc", b"other data"))), expected_hash(*files)
        )
        self.assertNotEqual(
            fetch.zip_hash(a_zip(files[0], ("m@v1.0.0/abd", b"data for abc"))), expected_hash(*files)
        )

    def test_a_zip_that_can_not_be_read_has_no_hash(self) -> None:
        # A file from the bucket can be anything. A truncated zip and a zip that unpacks to more than go
        # accepts get no hash, so they match no go.sum entry.
        data = a_zip(("m@v1.0.0/a", b"x" * 100))
        self.assertIsNone(fetch.zip_hash(data[:-10]))
        with mock.patch.object(fetch, "MAX_UNPACKED", 99):
            self.assertIsNone(fetch.zip_hash(data))


@contextlib.contextmanager
def shim_serving(files: dict[str, bytes], status: int = 204) -> Generator[tuple[str, dict[str, bytes]]]:
    """A stand-in for the shim's file server that serves `files` and answers every PUT with `status`.

    Yields the URL of `go/` and the bodies that it received, by request path.
    """
    received: dict[str, bytes] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802 (the name is http.server's)
            data = files.get(urllib.parse.unquote(self.path).removeprefix("/go/"))
            self.send_response(404 if data is None else 200)
            self.send_header("Content-Length", str(len(data or b"")))
            self.end_headers()
            self.wfile.write(data or b"")

        def do_PUT(self) -> None:  # noqa: N802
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
        self.scratch = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="go-fetch-test.", dir="/var/tmp"))
        )
        self.mod = fetch.Pin("rsc.io/quote", "v1.5.2", ".mod", QUOTE_MOD_HASH)
        self.zip = fetch.Pin(
            "rsc.io/quote", "v1.5.2", ".zip", expected_hash(("rsc.io/quote@v1.5.2/go.mod", QUOTE_MOD))
        )
        self.other = fetch.Pin("rsc.io/sampler", "v1.3.0", ".mod", "h1:other=")

    def test_the_file_proxy_comes_before_the_upstream_proxy(self) -> None:
        # Without files from the shim, GOPROXY is go's upstream default. With them, the file:// proxy comes
        # first, and go asks the upstream entries for every file that the file:// proxy doesn't have.
        self.assertEqual(fetch.goproxy(None), "https://proxy.golang.org,direct")
        self.assertEqual(
            fetch.goproxy(Path("/var/tmp/proxy")), "file:///var/tmp/proxy,https://proxy.golang.org,direct"
        )

    def test_only_files_that_match_go_sum_reach_the_file_proxy(self) -> None:
        # The shim serves a `.mod` file that matches go.sum, a `.zip` file that doesn't, and no file for a
        # third pin. Only the `.mod` file and a `.info` file beside it reach the file:// proxy. The bad
        # `.zip` file is reported, so that the push replaces it.
        proxy = self.scratch / "proxy"
        served_files = {self.mod.path: QUOTE_MOD, self.zip.path: b"a rewritten zip"}
        with contextlib.redirect_stderr(io.StringIO()) as said, shim_serving(served_files) as (url, _):
            served, bad = fetch.read_shim(url, [self.mod, self.zip, self.other], proxy)

        self.assertEqual(served, {self.mod})
        self.assertEqual(bad, {self.zip})
        self.assertIn("rsc.io/quote@v1.5.2.zip from the cache shim doesn't match go.sum", said.getvalue())
        self.assertEqual(
            sorted(str(path.relative_to(proxy)) for path in proxy.rglob("*") if path.is_file()),
            ["rsc.io/quote/@v/v1.5.2.info", "rsc.io/quote/@v/v1.5.2.mod"],
        )
        self.assertEqual(
            (proxy / "rsc.io/quote/@v/v1.5.2.info").read_text(encoding="utf-8"), '{"Version":"v1.5.2"}'
        )

    def test_the_downloaded_files_are_pushed_and_bad_copies_replaced(self) -> None:
        # After go downloaded the files, the push sends each one below the `go/` URL. A file whose copy in
        # the bucket didn't match go.sum is pushed with `?replace`.
        download = self.scratch / "download"
        for pin, data in ((self.mod, QUOTE_MOD), (self.zip, b"a zip")):
            (download / pin.path).parent.mkdir(parents=True, exist_ok=True)
            (download / pin.path).write_bytes(data)
        with shim_serving({}) as (url, received):
            fetch.push(url, [self.mod, self.zip], download, {self.zip})

        self.assertEqual(
            received,
            {
                "/go/rsc.io/quote/%40v/v1.5.2.mod": QUOTE_MOD,
                "/go/rsc.io/quote/%40v/v1.5.2.zip?replace": b"a zip",
            },
        )

    def test_a_failed_publish_stops_the_push(self) -> None:
        # A shim that can't write to the bucket answers 502, and every other file would wait for the same
        # timeout, so each connection stops with a warning after its first push.
        download = self.scratch / "download"
        pins = [
            fetch.Pin("rsc.io/quote", f"v1.0.{patch}", ".mod", "h1:")
            for patch in range(2 * fetch.CONNECTIONS)
        ]
        for pin in pins:
            (download / pin.path).parent.mkdir(parents=True, exist_ok=True)
            (download / pin.path).write_bytes(QUOTE_MOD)
        with contextlib.redirect_stderr(io.StringIO()) as said, shim_serving({}, 502) as (url, received):
            fetch.push(url, pins, download, set())

        self.assertEqual(len(received), fetch.CONNECTIONS)
        self.assertIn("could not publish", said.getvalue())

    def test_an_unreachable_shim_does_not_fail_the_fetch(self) -> None:
        # go fetches every file from upstream when the shim is gone, so reading from the shim only warns.
        with contextlib.redirect_stderr(io.StringIO()) as said:
            served, bad = fetch.read_shim(
                "http://127.0.0.1:1/go", [self.mod, self.zip], self.scratch / "proxy"
            )
        self.assertEqual((served, bad), (set(), set()))
        self.assertIn("failed", said.getvalue())
