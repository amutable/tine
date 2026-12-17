# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for the download of a file of a repository, and for the snapshot driver's command line.

The download tests replace the HTTP response.

buck test tine//package:test
"""

import http.client
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Self, override
from unittest import mock

import snapshotter


class Response:
    """A response that ends after `content`, `missing` bytes short of its Content-Length or with `error`."""

    def __init__(self, content: bytes, *, missing: int = 0, error: Exception | None = None) -> None:
        self.chunks = [content, b""]
        self.length = missing
        self.error = error

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def read(self, _size: int) -> bytes:
        if self.error is not None and len(self.chunks) == 1:
            raise self.error
        return self.chunks.pop(0)


class Download(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.enterContext(mock.patch("time.sleep"))
        self.output = io.BytesIO()

    def download(self, *responses: Response) -> None:
        with mock.patch.object(snapshotter, "urlopen", side_effect=responses):
            snapshotter.download("repo", "archive", "https://repo.invalid/archive", self.output)

    def test_a_cut_off_chunked_transfer_is_retried(self) -> None:
        # http.client raises IncompleteRead when a chunked transfer ends early. download() must retry
        # it and write only the content of the second, complete response.
        self.download(Response(b"arch", error=http.client.IncompleteRead(b"arch")), Response(b"archive\n"))
        self.assertEqual(self.output.getvalue(), b"archive\n")

    def test_a_transfer_short_of_its_length_is_retried(self) -> None:
        # http.client returns a body that ends before its Content-Length without an error. download()
        # must notice the missing bytes, retry and write only the content of the complete response.
        self.download(Response(b"arch", missing=4), Response(b"archive\n"))
        self.assertEqual(self.output.getvalue(), b"archive\n")

    def test_a_transfer_that_always_ends_early_fails(self) -> None:
        # When every attempt ends before its Content-Length, download() must give up with an error that
        # names the number of missing bytes.
        with self.assertRaisesRegex(ConnectionError, "ended 4 bytes early"):
            self.download(*(Response(b"arch", missing=4) for _ in range(4)))


class Run(unittest.TestCase):
    def test_writes_the_metadata_or_the_inventory_of_a_repository(self) -> None:
        # Without --repository, run() must write the metadata that the snapshot callable returns. With
        # it, run() must pass the spec and the directory to the inventory callable and write what it
        # returns. Use callables that record their arguments and compare the files run() writes.
        metadata = snapshotter.RepositoryMetadata(files=[], inline={"repomd.xml": "<repomd/>"})
        entry = snapshotter.PackageEntry(location="Packages/b/bash.rpm", size=1501148)
        seen: list[object] = []

        def snapshot(spec: snapshotter.Spec) -> snapshotter.RepositoryMetadata:
            seen.append(spec)
            return metadata

        def inventory(spec: snapshotter.Spec, repository: Path) -> dict[str, snapshotter.PackageEntry]:
            seen.append((spec, repository))
            return {"ab" * 32: entry}

        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            spec = {"id": "fedora", "baseurl": "https://mirror.invalid/fedora", "arch": "x86_64"}
            (root / "spec.json").write_text(json.dumps(spec))

            # Pin the metadata.
            argv = ["--spec", str(root / "spec.json"), "--out", str(root / "snapshot.json")]
            snapshotter.run("snapshot", snapshotter.Spec, snapshot, inventory, argv)
            self.assertEqual(json.loads((root / "snapshot.json").read_text()), {"metadata": metadata})

            # List the packages of the materialized repository.
            argv = [*argv[:3], str(root / "inventory.json"), "--repository", str(root / "repo")]
            snapshotter.run("snapshot", snapshotter.Spec, snapshot, inventory, argv)
            self.assertEqual(json.loads((root / "inventory.json").read_text()), {"ab" * 32: entry})

        self.assertEqual(seen, [spec, (spec, root / "repo")])


if __name__ == "__main__":
    unittest.main()
