# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Pin an alpm repository's database, and list the packages that the pinned database describes.

Unlike repomd, an alpm database is one file that carries no checksum of its own and no
content-addressed name, so the snapshot pins the bytes this refresh saw. That only stays buildable
against a mirror whose databases are immutable, which is what the Arch Linux Archive's dated trees
are.
"""

import sys
import tempfile
from pathlib import Path

from util import fail

import alpm
import snapshotter
from href import relative_href
from snapshotter import MetadataFile, PackageEntry, RepositoryMetadata


class Spec(snapshotter.Spec):
    db: str


def _inventory(rid: str, db: Path) -> dict[str, PackageEntry]:
    """Index a repository database by the content checksum of each package it serves."""
    packages: dict[str, PackageEntry] = {}
    for package in alpm.read_db(db, rid):
        what = f"package {package.id}"
        digest = snapshotter.checksum(rid, f"{what} %SHA256SUM%", package.sha256)
        if package.size <= 0:
            fail(f"{rid}: {what} has invalid %CSIZE% {package.size}")
        location = relative_href(rid, what, package.filename)
        if not alpm.is_package(location):
            fail(f"{rid}: {what} is not an alpm package: {location!r}")
        snapshotter.add_package(packages, rid, digest, PackageEntry(location=location, size=package.size))
    return packages


def pinned_inventory(spec: Spec, repository: Path) -> dict[str, PackageEntry]:
    """Index the pinned database of a materialized repository."""
    rid = spec["id"]
    return _inventory(rid, repository / relative_href(rid, "database", spec["db"]))


def snapshot_repository(spec: Spec) -> RepositoryMetadata:
    """Pin one repository's database."""
    rid, name = spec["id"], spec["db"]
    print(f"{rid}: snapshotting {name}…", file=sys.stderr)
    url = spec["baseurl"].rstrip("/") + "/" + relative_href(rid, "database", name)
    with tempfile.TemporaryFile() as stream:
        sha256, size = snapshotter.download(rid, "database", url, stream)
    return RepositoryMetadata(files=[MetadataFile(out=name, url=url, sha256=sha256, size=size)], inline={})


def main(argv: list[str] | None = None) -> None:
    snapshotter.run("snapshot", Spec, snapshot_repository, pinned_inventory, argv)


if __name__ == "__main__":
    main()
