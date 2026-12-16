#!/usr/bin/python3

# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Check out the packaging commit that a source checkout pins.

The pin is a JSON file in the checkout that maps each distro to a `repository`, a `ref`, a `commit` and
an optional `path` of the packaging directory, like a git pin of tine.lock.json. Some forges refuse to
serve a commit by its hash, so the driver fetches the ref and requires the commit to be on it.
"""

import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import TypedDict, cast

import specs
from util import fail, plain_tree_path

PIN_KEYS = ("commit", "ref", "repository")


class Spec(TypedDict):
    pin: str
    distro: str
    out: str


def read_pin(path: Path, distro: str) -> tuple[str, str, str, str | None]:
    """Return the repository, ref, commit and packaging directory that a pin file names for `distro`."""
    try:
        pins = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        fail(f"{path}: cannot read the packaging pin: {error}")
    if not isinstance(pins, dict):
        fail(f"{path}: the packaging pin must be a JSON object that maps each distro to its pin")
    if distro not in pins:
        fail(f"{path}: the packaging pin has no entry for {distro}")
    # Only the entry of `distro` is checked. The entries of other distros can be read by other tools,
    # and a mistake in one of them doesn't break this build.
    pin = pins[distro]
    if (
        not isinstance(pin, dict)
        or not set(PIN_KEYS) <= set(pin) <= {*PIN_KEYS, "path"}
        or not all(isinstance(value, str) and value for value in pin.values())
    ):
        fail(
            f"{path}: the packaging pin of {distro} must be an object of the strings {', '.join(PIN_KEYS)}"
            " and an optional path"
        )
    pin = cast(dict[str, str], pin)
    if not re.fullmatch(r"[0-9a-f]{40}", pin["commit"]):
        fail(
            f"{path}: the packaging pin's commit {pin['commit']!r} for {distro}"
            " is not 40 lowercase hex digits"
        )
    directory = pin.get("path")
    if directory is not None and not plain_tree_path(directory):
        fail(f"{path}: the packaging pin's path {directory!r} for {distro} is not a relative path like a/b")
    return pin["repository"], pin["ref"], pin["commit"], directory


def check_out(pin: Path, distro: str, out: Path) -> None:
    """Fill `out` with the tree of the commit that `pin` names for `distro`, or of its `path` only."""
    url, ref, commit, directory = read_pin(pin, distro)
    # A pin can name a repository in the project, such as the bundle in examples/package/rpm, relative to the
    # project root that the driver runs in. git read-tree runs in `out`, and a fetch of missing files from
    # there would resolve a relative path against `out`. git reads a url without `://` and without a `:`
    # before its first `/` as a path.
    if "://" not in url and ":" not in url.split("/", 1)[0]:
        url = str(Path(url).absolute())
    with tempfile.TemporaryDirectory() as repository:
        subprocess.run(["git", "init", "--quiet", "--bare", repository], check=True)
        # Avoid background `git maintenance run --auto` in the background; that would write into the
        # repository while the end of this block deletes it, and the deletion then fails.
        git = ["git", "-c", "maintenance.auto=false", f"--git-dir={repository}", f"--work-tree={out}"]
        subprocess.run([*git, "remote", "add", "origin", url], check=True)
        # A repository can contain much more than the packaging: the upstream sources and their history, or
        # the packaging of every other package. The fetch of a `path` leaves out the contents of the files,
        # and git read-tree fetches the files in `path` only.
        options = ["--filter=blob:none"] if directory is not None else []
        fetched = subprocess.run([*git, "fetch", "--quiet", *options, "--", "origin", ref])
        if fetched.returncode:
            fail(f"{pin}: cannot fetch {ref} from {url}")
        ancestor = subprocess.run(
            [*git, "merge-base", "--is-ancestor", commit, "FETCH_HEAD"], stderr=subprocess.DEVNULL
        )
        if ancestor.returncode:
            fail(f"{pin}: commit {commit} is not on {ref} of {url}")
        out.mkdir()
        # git read-tree fails when the commit has no directory at `path`, and when it can't fetch the files
        # of `path`. git prints the reason.
        tree = commit if directory is None else f"{commit}:{directory}"
        if subprocess.run([*git, "read-tree", "-u", "--reset", tree]).returncode:
            fail(f"{pin}: cannot check out {directory or 'the tree'} of commit {commit} from {url}")
    # The build drivers copy the files at the top of the tree into the build outside the chroot, and the
    # whole project is readable there. The copy follows symlinks, so a symlink to a file of the project
    # would put that file into the package.
    if links := sorted(path.name for path in out.iterdir() if path.is_symlink()):
        fail(
            f"{pin}: commit {commit} contains symlinks at the top of {directory or 'its tree'}:"
            f" {', '.join(links)}"
        )


def main(argv: list[str] | None = None) -> None:
    """Parse an invocation and check out the pinned packaging."""
    spec = specs.parse(Spec, "packaging", argv)
    check_out(Path(spec["pin"]), spec["distro"], Path(spec["out"]))


if __name__ == "__main__":
    main()
