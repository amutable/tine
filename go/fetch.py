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

With a shared cache, go asks the cache shim for the modules first, and the fetch pushes the module cache
to the shim afterwards. A builder's shim publishes it, so that the modules stay available after their
origin dropped them.
"""

import filecmp
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import TypedDict

import specs
import toolchain
from util import fail

import fileclient

# go's upstream default GOPROXY, which is where the modules come from without the shim.
UPSTREAM = "https://proxy.golang.org,direct"

# A module proxy serves the `.info`, `.mod` and `.zip` file of each module version. The module cache
# contains them under the same paths.
MODULE_FILES = (".info", ".mod", ".zip")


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


def goproxy(shim: str | None) -> str:
    """The GOPROXY list, with the shim first when there is one.

    A `|` after the shim makes go ask the next entry after any error, not only after a 404. A shim
    that is gone or broken then can't fail the fetch.
    """
    return UPSTREAM if shim is None else f"{shim}|{UPSTREAM}"


def module_files(download: Path) -> Iterator[tuple[str, Path]]:
    """Each `.info`, `.mod` and `.zip` file below `download`, under its path in the proxy protocol.

    The `sumdb` directory and go's lock and hash files are left out: the shim doesn't serve them.
    """
    for path in sorted(download.glob("**/@v/*")):
        if path.suffix in MODULE_FILES and path.is_file():
            yield path.relative_to(download).as_posix(), path


def push(shim: str, download: Path, replace: bool) -> None:
    """Hand every module file below `download` to the shim, which publishes it to the bucket.

    go checked each file against go.sum or the checksum database when it downloaded it. A failure
    is reported and leaves the fetch alone: the build has its modules either way.

    `replace` makes the shim replace the bucket's copy of a file when its bytes differ.
    """
    with fileclient.Connection(shim, "go-fetch") as connection:
        for path, file in module_files(download):
            if not connection.push(path, file.read_bytes(), replace):
                return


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
    env |= {
        "GOCACHE": str(scratch / "gocache"),
        # Only the user's env file, never $GOROOT/go.env, which is why everything this action
        # depends on is spelled out below instead of left to the box's go.
        "GOENV": "off",
        # The cache below is a declared output, Buck has to be able to delete and write it
        "GOFLAGS": "-modcacherw",
        "GOMODCACHE": str(module_cache_dir),
        # What vouches for the modules that go.sum does not pin. This and UPSTREAM are go's
        # upstream defaults, but a distribution is free to patch them: Fedora shipped `direct`
        # with no checksum database for a while, which would have made this action trust
        # whatever a repository served.
        "GOSUMDB": "sum.golang.org",
        # With GOTOOLCHAIN=local, go never downloads the toolchain that a go.mod names in its go
        # or toolchain line.
        "GOTOOLCHAIN": "local",
        # This action stages only go.mod and go.sum files, so a go.work in a parent directory
        # comes from outside the checkout. Without GOWORK=off, go would resolve modules with it.
        "GOWORK": "off",
    }

    def download(proxy: str) -> bool:
        return (
            subprocess.run(["go", "mod", "download"], cwd=module, env=env | {"GOPROXY": proxy}).returncode
            == 0
        )

    # The box passes TINE_CACHE_FILES in without putting it on the command line, so it doesn't change the
    # action digest.
    shim = fileclient.url("go")
    replace = False
    if not download(goproxy(shim)):
        if shim is None:
            fail("go-fetch: go mod download failed")
        # go refuses a module file that doesn't match go.sum, and doesn't ask the next GOPROXY entry
        # then. A bad file in the cache bucket would fail every fetch of that module, so go fetches
        # again without the shim, and the push replaces the bucket's copies that differ.
        print("go-fetch: go mod download failed with the cache shim; trying without it", file=sys.stderr)
        if not download(UPSTREAM):
            fail("go-fetch: go mod download failed")
        replace = True

    # Downloading does not extend go.sum, but repairing a go.mod that disagrees with it writes the
    # module graph's go.mod hashes into the staged go.sum on the way. So a go.sum that comes back
    # changed is one with incomplete pins, which the build would fail on further along.
    if not filecmp.cmp(spec["sum"], module / "go.sum", shallow=False):
        fail(
            "go-fetch: go.sum is missing go.mod hashes of the module graph; "
            "run `go mod tidy` and commit the result"
        )

    if shim is not None:
        push(shim, module_cache_dir / "cache" / "download", replace)


if __name__ == "__main__":
    main()
