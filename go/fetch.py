#!/usr/bin/python3

# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Download the modules a Go project's go.sum pins, ahead of its offline build.

This is the one online step of a Go build, and go itself is the verifier: a download is checked
against the committed go.sum where that has an entry for it, and against the checksum database
otherwise, because `go mod download` deliberately does not extend go.sum (golang.org/issue/45332).
Which means the committed go.sum is enforced by the offline build rather than here: it refuses to
use a module the go.sum does not pin, so nothing unpinned can reach a binary either way.

The go.sum's h1: hashes are dirhashes over a module's contents, not hashes of the bytes a proxy
serves, which is why Buck cannot check them and go has to. The project's go.mod and the go.mod of
each module it replaces with a directory determine the build list, so no Go source file enters
this action. The resulting module cache doubles as the file:// proxy the offline build reads.

With a shared cache, the fetch first reads the `.mod` and `.zip` files that go.sum pins from the cache
shim. It checks each file against go.sum and gives go the files that match in a file:// proxy, which go
asks before proxy.golang.org. Afterwards, the fetch pushes the files that go downloaded from elsewhere to
the shim. A builder's shim publishes them, so that the modules stay available after their origin dropped
them.
"""

import base64
import contextlib
import filecmp
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple, TypedDict

import specs
import toolchain
from util import fail

import fileclient

# go's upstream default GOPROXY, which is where the modules come from without the shim.
UPSTREAM = "https://proxy.golang.org,direct"

# The fetch reads from and pushes to the shim over `CONNECTIONS` connections at a time. The shim's file
# server handles 8 requests at a time.
CONNECTIONS = 8

# go refuses a module zip that contains more than 500 MiB of files. The check of a zip from the shim stops
# at the same size, so that a small zip that unpacks to a huge size can't take up the fetch's time.
MAX_UNPACKED = 500 << 20


class Spec(TypedDict):
    # The project's go.mod, relative to the source directory. It is a key of `modules`.
    mod: str
    # The module cache directory to fill, `cache/download` in the proxy layout, kept across fetches.
    module_cache_dir: str
    # Maps each go.mod path, relative to the source directory, to the file to copy there. It
    # contains `mod` and the go.mod of each module that `mod` replaces with a directory.
    modules: dict[str, str]
    # The project's go.sum, which go checks a download against wherever it pins one.
    sum: str
    # A Go root directory whose bin/go fetches the modules, or None to use the box's go.
    toolchain: str | None


def stage(spec: Spec, tree: Path) -> Path:
    """Copy the go.mod files and the go.sum into `tree`, and return the project's module directory."""
    assert spec["mod"] in spec["modules"], f"go-fetch: {spec['mod']} is not among the staged modules"

    # `go mod download` runs in the module directory and reads only go.mod and go.sum files. A
    # replace directive names a directory relative to the project's go.mod, so each go.mod is copied
    # to the same path in `tree` as in the source directory. The files are copies because go edits
    # go.sum in place when entries are missing.
    tree.mkdir()
    for path, source in spec["modules"].items():
        staged = tree / path
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, staged)
    module = (tree / spec["mod"]).parent
    shutil.copy(spec["sum"], module / "go.sum")
    return module


class Pin(NamedTuple):
    """A `.mod` or `.zip` file that go.sum pins, with its h1: hash."""

    module: str
    version: str
    extension: str
    hash: str

    @property
    def path(self) -> str:
        """The path of the file in the module proxy protocol and in the module cache's `cache/download`."""
        return f"{escape(self.module)}/@v/{escape(self.version)}{self.extension}"


def escape(path: str) -> str:
    """Return a module path or version in the escaped form of the module proxy protocol.

    The escaped form writes an uppercase letter as `!` and its lowercase.
    """
    return re.sub(r"[A-Z]", lambda match: "!" + match[0].lower(), path)


def pins(go_sum: Path) -> list[Pin]:
    """The `.mod` and `.zip` files that `go_sum` pins.

    A line `<module> <version>/go.mod h1:<hash>` pins the go.mod file of a module version, and a line
    `<module> <version> h1:<hash>` pins its zip.
    """
    found = []
    for line in go_sum.read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if len(fields) != 3 or not fields[2].startswith("h1:"):
            continue
        module, version, pinned = fields
        if version.endswith("/go.mod"):
            found.append(Pin(module, version.removesuffix("/go.mod"), ".mod", pinned))
        else:
            found.append(Pin(module, version, ".zip", pinned))
    return found


def hash1(files: list[tuple[str, str]]) -> str | None:
    """The h1: hash of files, given as pairs of a name and the hex SHA-256 of the file's content.

    golang.org/x/mod/sumdb/dirhash.Hash1 computes the same hash: the SHA-256 of a line `<hex>  <name>` for
    each file, sorted by name. None for a name that contains a newline, which Hash1 refuses.
    """
    summary = hashlib.sha256()
    for name, digest in sorted(files):
        if "\n" in name:
            return None
        summary.update(f"{digest}  {name}\n".encode())
    return "h1:" + base64.b64encode(summary.digest()).decode()


def mod_hash(data: bytes) -> str | None:
    """The h1: hash that go.sum pins for the go.mod file `data`: the hash of one file named `go.mod`."""
    return hash1([("go.mod", hashlib.sha256(data).hexdigest())])


def zip_hash(data: bytes) -> str | None:
    """The h1: hash that go.sum pins for the module zip `data`, or None for a zip that can't be read.

    The hash covers the name and the content of every file in the zip, as in dirhash.HashZip. A name that
    occurs twice counts twice, with the content of its last file, like in HashZip.
    """
    files = []
    unpacked = 0
    try:
        # go reads every name as UTF-8, even without the zip's flag for UTF-8 names.
        with zipfile.ZipFile(io.BytesIO(data), metadata_encoding="utf-8") as archive:
            for name in archive.namelist():
                digest = hashlib.sha256()
                with archive.open(name) as member:
                    while chunk := member.read(1 << 20):
                        unpacked += len(chunk)
                        if unpacked > MAX_UNPACKED:
                            return None
                        digest.update(chunk)
                files.append((name, digest.hexdigest()))
    # The data comes from the bucket, so any error of the zip reader only means that the file is bad.
    except zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError, ValueError:
        return None
    return hash1(files)


def matches(pin: Pin, data: bytes) -> bool:
    """Whether `data` is the file that `pin` pins."""
    return (mod_hash if pin.extension == ".mod" else zip_hash)(data) == pin.hash


def info(version: str) -> str:
    """A `.info` file that contains only `version`, the one field of it that go needs."""
    return json.dumps({"Version": version}, separators=(",", ":"))


def each_connection[T](shim: str, items: list[T], work: Callable[[fileclient.Connection, T], bool]) -> None:
    """Call `work` for each item, over `CONNECTIONS` connections to the shim at a time.

    A connection stops at the first item for which `work` returns False.
    """

    def run(chunk: list[T]) -> None:
        with fileclient.Connection(shim, "go-fetch") as connection:
            for item in chunk:
                if not work(connection, item):
                    return

    with ThreadPoolExecutor(CONNECTIONS) as pool:
        list(pool.map(run, [items[start::CONNECTIONS] for start in range(CONNECTIONS)]))


def read_shim(shim: str, wanted: list[Pin], proxy: Path) -> tuple[set[Pin], set[Pin]]:
    """Write the files that the shim has and that match go.sum into `proxy`, in the module proxy layout.

    Returns the files that the shim served, and the files whose copy in the bucket doesn't match go.sum.
    """
    served: set[Pin] = set()
    bad: set[Pin] = set()

    def read(connection: fileclient.Connection, pin: Pin) -> bool:
        data = connection.get(pin.path)
        if data is None:
            return connection.reachable
        if not matches(pin, data):
            connection.warn(
                f"{pin.module}@{pin.version}{pin.extension} from the cache shim doesn't match go.sum"
            )
            bad.add(pin)
            return True
        file = proxy / pin.path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
        # go asks for the `.info` file of a version before its other files.
        file.with_suffix(".info").write_text(info(pin.version), encoding="utf-8")
        served.add(pin)
        return True

    each_connection(shim, wanted, read)
    return served, bad


def push(shim: str, downloaded: list[Pin], download: Path, bad: set[Pin]) -> None:
    """Hand the files that go downloaded to the shim, which publishes them to the bucket.

    go checked each file against go.sum when it downloaded it. The shim replaces the bucket's copy of a file
    in `bad`. A failure is reported and leaves the fetch alone: the build has its modules either way.
    """
    each_connection(
        shim,
        downloaded,
        lambda connection, pin: connection.push(pin.path, (download / pin.path).read_bytes(), pin in bad),
    )


def goproxy(proxy: Path | None) -> str:
    """The GOPROXY list, with the file:// proxy of the files from the shim first when there is one.

    go asks the next entry for a file that the file:// proxy doesn't have.
    """
    return UPSTREAM if proxy is None else f"{proxy.as_uri()},{UPSTREAM}"


def normalize(module_cache_dir: Path) -> None:
    """Remove the files from the module cache that depend on where go fetched each module.

    The module cache is the action's output. A module that go fetches from its repository leaves a clone
    below `cache/vcs`, and a lookup in the checksum database leaves tiles below `cache/download/sumdb`. The
    offline build reads neither. go doesn't check a `.info` file against go.sum or the checksum database,
    and the shim, proxy.golang.org and the module's repository write different `Time` and `Origin` fields
    into it.
    Every `.info` file is rewritten to contain only its version.
    """
    download = module_cache_dir / "cache" / "download"
    for directory in (module_cache_dir / "cache" / "vcs", download / "sumdb"):
        # Any other error fails the fetch, because a directory that stays behind makes the output depend on
        # where go fetched the modules.
        with contextlib.suppress(FileNotFoundError):
            shutil.rmtree(directory)
    for path in download.glob("**/@v/*.info"):
        # The file name contains the version in the proxy protocol's escaped form, which writes an
        # uppercase letter as `!` and its lowercase.
        version = re.sub(r"!([a-z])", lambda match: match[1].upper(), path.name.removesuffix(".info"))
        path.write_text(info(version), encoding="utf-8")


def main(argv: list[str] | None = None) -> None:
    spec = specs.parse(Spec, "go-fetch", argv)
    # The sandbox points TMPDIR at /var/tmp, which it backs with the action's scratch space.
    scratch = Path(tempfile.gettempdir())
    module = stage(spec, scratch / "source")

    module_cache_dir = Path(spec["module_cache_dir"]).resolve()
    module_cache_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    if spec["toolchain"] is not None:
        env |= toolchain.env(Path(spec["toolchain"]), env)

    # `tine buck` sets TINE_CACHE_FILES to the URL of the shim's file server. An incremental fetch keeps the
    # module cache, and the files in it already need neither the shim nor a push.
    shim = fileclient.url("go")
    download = module_cache_dir / "cache" / "download"
    wanted: list[Pin] = []
    proxy = None
    served: set[Pin] = set()
    bad: set[Pin] = set()
    if shim is not None:
        wanted = [pin for pin in pins(module / "go.sum") if not (download / pin.path).exists()]
        # go needs an absolute path in a file:// URL.
        proxy = (scratch / "proxy").absolute()
        served, bad = read_shim(shim, wanted, proxy)
    subprocess.run(
        ["go", "mod", "download"],
        check=True,
        cwd=module,
        env=env
        | {
            "GOCACHE": str(scratch / "gocache"),
            # Only the user's env file, never $GOROOT/go.env, which is why everything this action
            # depends on is spelled out below instead of left to the box's go.
            "GOENV": "off",
            # The cache below is a declared output, Buck has to be able to delete and write it
            "GOFLAGS": "-modcacherw",
            "GOMODCACHE": str(module_cache_dir),
            # Where the modules come from and what vouches for the ones go.sum does not pin. UPSTREAM
            # and the checksum database are go's upstream defaults, but a distribution is free to patch
            # them: Fedora shipped `direct` with no checksum database for a while, which would have made
            # this action trust whatever a repository served.
            "GOPROXY": goproxy(proxy if served else None),
            "GOSUMDB": "sum.golang.org",
            # With GOTOOLCHAIN=local, go never downloads the toolchain that a go.mod names in its go
            # or toolchain line.
            "GOTOOLCHAIN": "local",
            # This action stages only go.mod and go.sum files, so a go.work in a parent directory
            # comes from outside the checkout. Without GOWORK=off, go would resolve modules with it.
            "GOWORK": "off",
        },
    )

    # Downloading does not extend go.sum, but repairing a go.mod that disagrees with it writes the
    # module graph's go.mod hashes into the staged go.sum on the way. So a go.sum that comes back
    # changed is one with incomplete pins, which the build would fail on further along.
    if not filecmp.cmp(spec["sum"], module / "go.sum", shallow=False):
        fail(
            "go-fetch: go.sum is missing go.mod hashes of the module graph; "
            "run `go mod tidy` and commit the result"
        )

    normalize(module_cache_dir)
    if shim is not None:
        downloaded = [pin for pin in wanted if pin not in served and (download / pin.path).is_file()]
        push(shim, downloaded, download, bad)


if __name__ == "__main__":
    main()
