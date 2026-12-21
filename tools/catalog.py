# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Refresh pure catalog snapshots, then resolve box transactions against those pins.

With `--advance`, repositories pinned to a mirror that publishes snapshots first advance their pin in
the catalog's pins.json to the newest snapshot: an rpmrepo gateway enumerates them, a koji compose
directory lists its composes and says which have finished, the Arch Linux Archive publishes a tree
per day and records when it last finished one, and the Debian archive lists every timestamp it
holds. Repositories of one pin group advance together, and rolling back means
editing the pin.
A go.releases target pins one Go release per minor version in pins.json, and its snapshot contains the
archives of those releases. An advance pins the newest patch release of every minor version from Go 1.21
on that go.dev lists.

Remote box-lock entries retain their package transports, so a repository's package pool keeps
the committed box available after its repodata advances.

A repository's declared signing keys are fetched once, by fingerprint, and the file is never
rewritten afterwards. Whether a file is the declared key is the build's check, with the package
system's own tools.

The host orchestrator discovers refresh targets and takes each result from the driver's stdout,
so refreshing and verifying run one command and only the host decides where an output belongs.
Nested Buck runs daemon-less in the inherited isolation directory, one invocation per command.
"""

import argparse
import base64
import contextlib
import difflib
import functools
import itertools
import json
import re
import subprocess
import sys
import urllib.error
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from util import (
    atomic_write_text,
    buck2_argv,
    buck_output,
    commit_paths,
    fail,
    package_directory,
    urlopen,
    with_retries,
)

DEFAULT_CATALOG = "catalog//"
BOX_LOCK_LABEL = "tine:box-lock"
# Keep in sync with the lock targets `box.new` declares in box/build.bzl.
BOX_LOCK_INFIX = ".lock."
REMOTE_REPOSITORY_LABEL = "tine:remote-repository"
RPM_REMOTE_REPOSITORY_LABEL = "tine:rpm-remote-repository"
PACMAN_REMOTE_REPOSITORY_LABEL = "tine:pacman-remote-repository"
DEB_REMOTE_REPOSITORY_LABEL = "tine:deb-remote-repository"
# Keep in sync with _GO_RELEASES_LABEL in go/rules.bzl.
GO_RELEASES_LABEL = "tine:go-releases"
# Keep in sync with package/pins.bzl, which reads the file, and with declare_remote_repository in
# package/repository.bzl, which records the key of a repository's pin in its metadata.
PINS = "pins.json"
PIN_GROUP = "tine.pin"

# Keep in sync with SIGNING_KEY_DIRECTORY/SIGNING_KEY_SUFFIX in package/repository.bzl.
SIGNING_KEY_DIRECTORY = Path("snapshot/key")
SIGNING_KEY_SUFFIX = ".key"

ARMOR_HEADER = b"-----BEGIN PGP PUBLIC KEY BLOCK-----"
ARMOR_FOOTER = b"-----END PGP PUBLIC KEY BLOCK-----"
# How a binary OpenPGP stream that opens with a public-key packet starts: tag 6 in either framing.
_PUBLIC_KEY_PACKET = (0x98, 0x99, 0x9A, 0xC6)


def _catalog_pattern(catalog: str) -> str:
    package = catalog.removesuffix(":")
    if "//" not in package or ":" in package or "..." in package:
        fail(f"catalog: expected a package label, got {catalog!r}")
    return f"{package}:"


def _targets_with_label(catalog: str, label: str) -> list[str]:
    """Targets carrying `label` in the selected catalog package."""
    return sorted(buck_output("uquery", f"attrfilter(labels, '{label}', {catalog})").split())


def _name_of(target: str) -> str:
    return target.rsplit(":", 1)[1]


def _catalog_directory(targets: list[str]) -> Path:
    packages = {target.rsplit(":", 1)[0] for target in targets}
    if len(packages) != 1:
        fail(f"catalog: expected targets in one package, found {sorted(packages)}")
    return package_directory(packages.pop())


def _lock_path(kind: str, stem: str, architecture: str) -> Path:
    """Where one architecture's committed lock lives, relative to the catalog package.

    Keep in sync with `_repository_lock_path`/`box_lock_path` in package/repository.bzl, which read it.
    """
    return Path("snapshot") / kind / f"{stem}.{architecture}.json"


def _repository_lock_path(target: str, architecture: str) -> Path:
    name = _name_of(target)
    if not name.endswith(".repository"):
        fail(f"catalog: {target} does not end with '.repository'")
    return _lock_path("repo", name.removesuffix(".repository"), architecture)


def _box_lock_parts(target: str) -> tuple[str, str]:
    """The box a `<box>.lock.<architecture>` target resolves, and the architecture it resolves for."""
    # An architecture name has no dot in it, so the last infix is the one.
    box, separator, architecture = _name_of(target).rpartition(BOX_LOCK_INFIX)
    if not separator or not box.endswith(".box"):
        fail(f"catalog: {target} is not a <name>.box{BOX_LOCK_INFIX}<architecture> target")
    return box, architecture


def _box_lock_path(target: str) -> Path:
    box, architecture = _box_lock_parts(target)
    return _lock_path("box", box.removesuffix(".box"), architecture)


def _go_releases_path(target: str) -> Path:
    """Where the committed snapshot of a go.releases target lives, relative to the catalog package.

    Keep in sync with `go_releases_snapshot_path` in go/rules.bzl, which reads it.
    """
    name = _name_of(target)
    if not name.endswith(".releases"):
        fail(f"catalog: {target} does not end with '.releases'")
    return Path("snapshot") / "go" / f"{name.removesuffix('.releases')}.json"


def _run(target: str, *arguments: str) -> str:
    """Run a refresh target, returning what it wrote to stdout.

    Buck execs the target rather than piping it, and its own output is on stderr, so stdout is
    the driver's alone. That is the only channel out: the hermetic sandbox a driver runs in binds
    the project and nothing else, so a path outside it would land in the sandbox's own tmpfs.
    """
    # Mute nested Buck while preserving driver progress on stderr.
    command = buck2_argv("-v", "0", "run", target, "--console", "none", "--", "--out", "-", *arguments)
    return subprocess.run(command, check=True, stdout=subprocess.PIPE, encoding="utf-8").stdout


@dataclass(frozen=True)
class Pin:
    """One repository's mirror pin, as the catalog declares it."""

    target: str
    mirror: str
    # The key of the pin in pins.json, shared by every repository of one pin group.
    group: str
    # Exactly as pins.json contains it, `$basearch` included.
    snapshot: str
    # What the mirror serves, and so what the pin names one snapshot of each.
    architectures: tuple[str, ...]

    @property
    def name(self) -> str:
        """The repository's target name, as progress and errors report it."""
        return _name_of(self.target)


def _pinned_repositories(catalog: str, label: str, prefix: str) -> list[Pin]:
    """The repositories in `catalog` whose base URLs come from a `<prefix>.*` mirror pin."""
    out = buck_output(
        "uquery",
        "--json",
        "--output-attribute=^(architectures|metadata)$",
        f"attrfilter(labels, '{label}', {catalog})",
    )
    pins = []
    for target, attributes in sorted(json.loads(out).items()):
        metadata = attributes.get("metadata") or {}
        pin = {
            key.removeprefix(f"{prefix}."): value
            for key, value in metadata.items()
            if key.startswith(f"{prefix}.")
        }
        if "snapshot" in pin and "mirror" in pin:
            pins.append(
                Pin(
                    target=target,
                    mirror=pin["mirror"],
                    group=metadata[PIN_GROUP],
                    snapshot=pin["snapshot"],
                    architectures=tuple(attributes["architectures"]),
                )
            )
    return pins


class _Checkout:
    """The files a refresh writes, and what they held before, so a failed one puts them back.

    A refresh has to write as it goes: the advanced pin is what the snapshots are taken at, and a
    snapshot has to be on disk before the box that reads it resolves. Left half done, the advanced
    pin beside the old snapshots builds neither the old catalog nor the new, so a failure restores
    every file to what the checkout held.
    """

    def __init__(self) -> None:
        self._originals: dict[Path, str | None] = {}

    def write(self, path: Path, content: str) -> None:
        if path not in self._originals:
            self._originals[path] = path.read_text(encoding="utf-8") if path.exists() else None
        atomic_write_text(path, content)

    def restore(self) -> None:
        """Put every written file back, all of them even if one refuses, then report the first refusal."""
        failed: Exception | None = None
        for path, content in self._originals.items():
            try:
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write_text(path, content)
            except OSError as error:
                failed = failed or error
        self._originals.clear()
        if failed is not None:
            raise failed


def _served_architectures(repositories: list[str]) -> dict[str, tuple[str, ...]]:
    """The architectures each repository's mirror serves, and so the locks it keeps."""
    out = buck_output(
        "uquery",
        "--json",
        "--output-attribute=^architectures$",
        f"set({' '.join(repositories)})",
    )
    return {
        target: tuple(sorted(attributes["architectures"])) for target, attributes in json.loads(out).items()
    }


def _write_pin(checkout: _Checkout, pin_file: Path, key: str, field: str, value: object) -> None:
    # A project that uses tine's catalog reads the pins.json of its tine checkout. The tine checkout is a
    # separate git repository, or the project's git repository ignores it. A commit of the project can't
    # record a change to that pins.json. The project gets newer pins of tine's catalog by bumping its tine
    # version.
    toplevel = ["git", "rev-parse", "--show-toplevel"]
    project = subprocess.run(toplevel, check=True, capture_output=True, encoding="utf-8").stdout
    owner = subprocess.run(
        toplevel, cwd=pin_file.parent, check=True, capture_output=True, encoding="utf-8"
    ).stdout
    ignored = subprocess.run(["git", "check-ignore", "--quiet", "--", str(pin_file)]).returncode == 0
    if owner != project or ignored:
        fail(
            f"catalog: {pin_file} isn't part of the repository of {Path.cwd()}; bump tine for newer pins "
            "of its catalog, or declare a catalog cell in tine.toml to pin the project's own targets"
        )
    data = json.loads(pin_file.read_text(encoding="utf-8"))
    data.setdefault(key, {})[field] = value
    checkout.write(pin_file, json.dumps(data, indent=2, sort_keys=True) + "\n")


def _advance(
    checkout: _Checkout,
    repositories: list[Pin],
    selected: set[str],
    newest: Callable[[list[Pin]], str],
    pin_file: Path,
) -> int:
    """Advance each pin group once, so its repositories stay on one snapshot; how many moved."""
    groups: dict[str, list[Pin]] = {}
    for pin in repositories:
        groups.setdefault(pin.group, []).append(pin)

    advanced = 0
    for group, pins in sorted(groups.items()):
        # Grouping is over the whole catalog, not the selection, because moving a group's pin moves
        # every repository of the group. A group the caller is not about to re-snapshot in full
        # therefore has to stay where it is.
        names = ", ".join(pin.name for pin in pins)
        current = pins[0].snapshot
        if not {pin.target for pin in pins} <= selected:
            print(f"==> leaving {names} on {current} (outside this refresh)", file=sys.stderr)
            continue
        wanted = newest(pins)
        if wanted != current:
            print(f"==> advancing {names} to {wanted} (from {current})", file=sys.stderr)
            _write_pin(checkout, pin_file, group, "snapshot", wanted)
            advanced += 1
    return advanced


def _series(snapshot: str) -> str:
    """A snapshot id's series: everything before the trailing datestamp (rpmrepo's naming)."""
    return snapshot.rsplit("-", 1)[0]


def _datestamp(snapshot: str) -> str:
    """A snapshot id's trailing datestamp."""
    return snapshot.rsplit("-", 1)[1]


def _pinned_snapshot(pin: Pin, architecture: str) -> str:
    """The snapshot id one architecture of a pinned repository is served from, as the mirror spells it.

    The rule that expands the pin's placeholder writes it into that architecture's snapshot spec,
    so this reads it from there.
    """
    # Keep the subtarget name in sync with `_manifest_subtarget` in package/repository.bzl.
    subtarget = f"{pin.target}[manifest.{architecture}]"
    manifest = buck_output("build", "--show-full-simple-output", subtarget)
    spec = cast(dict[str, str], json.loads(Path(manifest).read_text(encoding="utf-8")))
    return spec["baseurl"].rsplit("/", 1)[1]


def _newest_rpmrepo_snapshot(pins: list[Pin]) -> str:
    """The newest snapshot every repository and architecture sharing one rpmrepo pin can move to.

    The answer is a pin like the one read, placeholder and all: a refresh moves the datestamp and
    leaves the shape of the id the catalog maintains alone.
    """
    offers = {
        f"{pin.name} ({architecture})": _newest_snapshot(
            pin.name, pin.mirror, _series(_pinned_snapshot(pin, architecture))
        )
        for pin in pins
        for architecture in pin.architectures
    }
    # A group shares its pin, so any member's series is the series of all of them.
    wanted = {f"{_series(pins[0].snapshot)}-{_datestamp(offer)}" for offer in offers.values()}
    if len(wanted) != 1:
        detail = ", ".join(f"{who} offers {offer}" for who, offer in sorted(offers.items()))
        fail(f"catalog: one pin cannot advance to several snapshots: {detail}")
    return wanted.pop()


def _newest_snapshot(repository: str, mirror: str, series: str) -> str:
    """The newest snapshot of `series` that the mirror's gateway enumerates."""
    gateway, found, _ = mirror.partition("/v2/mirror/")
    if not found:
        fail(f"{repository}: mirror {mirror!r} is not an rpmrepo /v2/mirror/ URL")

    def enumerate_snapshots() -> list[object]:
        with urlopen(gateway + "/v2/enumerate", agent="tine-catalog") as response:
            return cast(list[object], json.load(response))

    snapshots = with_retries(f"{repository}: enumerate", enumerate_snapshots)
    matches = [s for s in snapshots if isinstance(s, str) and _series(s) == series]
    if not matches:
        fail(f"{repository}: the mirror enumerates no {series!r} snapshots")
    # Snapshot ids end in a datestamp, so the newest sorts last.
    return max(matches)


# `<series>-<YYYYMMDD>[.<type>].<respin>`, as productmd names a compose, e.g. Fedora-Rawhide-20261220.n.0.
# Keep in sync with `_koji_pin` in distribution/fedora.bzl, which checks a pin.
_KOJI_COMPOSE_ID = re.compile(r"(?P<series>.+)-(?P<date>\d{8})(?P<type>\.[a-z]+)?\.(?P<respin>\d+)")

# A compose's STATUS once pungi has finished it. Its repositories are complete then, even when some
# image failed (FINISHED_INCOMPLETE, the norm for a rawhide nightly); a DOOMED or TERMINATED one stopped
# halfway.
_KOJI_FINISHED = {"FINISHED", "FINISHED_INCOMPLETE"}


def _koji_compose(compose: str) -> tuple[tuple[str, str | None], tuple[str, int]] | None:
    """A compose ID's series and type, which an advance keeps, and its place in them, or None."""
    match = _KOJI_COMPOSE_ID.fullmatch(compose)
    if match is None:
        return None
    series, kind, date, respin = cast(
        tuple[str, str | None, str, str], match.group("series", "type", "date", "respin")
    )
    return (series, kind), (date, int(respin))


def _read_koji(what: str, url: str) -> str | None:
    """A text file or directory index on koji, or None if it does not exist."""

    def read() -> str | None:
        try:
            with urlopen(url, agent="tine-catalog") as response:
                return response.read().decode()
        # A compose lists before it writes its STATUS.
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            return None

    return with_retries(what, read)


def _newest_koji_compose(pins: list[Pin]) -> str:
    """The newest finished compose of the pinned compose's series and type.

    The pin's mirror is a koji directory of composes, whose index lists what koji still keeps: about
    two weeks of nightlies. A compose shows up there when it starts, and pungi rewrites some of its
    files until its STATUS says it finished. Every repository in a group shares the pin, so the
    first one's directory answers for all of them.
    """
    pin = pins[0]
    current = _koji_compose(pin.snapshot)
    if current is None:
        fail(f"{pin.name}: {pin.snapshot!r} is not a koji compose ID")
    kind, place = current
    directory = pin.mirror.rstrip("/") + "/"
    index = _read_koji(f"{pin.name}: list composes", directory)
    if index is None:
        fail(f"{pin.name}: koji has no compose directory {directory}")
    newer = []
    for compose in cast(list[str], re.findall(r'href="([^"/]+)/"', index)):
        listed = _koji_compose(compose)
        if listed is not None and listed[0] == kind and listed[1] > place:
            newer.append((listed[1], compose))
    for _, compose in sorted(newer, reverse=True):
        status = _read_koji(f"{pin.name}: {compose} status", f"{directory}{compose}/STATUS")
        status = status.strip() if status is not None else "no STATUS"
        if status in _KOJI_FINISHED:
            return compose
        print(f"==> {pin.name}: skipping {compose} ({status})", file=sys.stderr)
    # An advance never moves a pin backwards.
    return pin.snapshot


def _newest_archive_snapshot(pins: list[Pin]) -> str:
    """The newest day the archive has finished publishing.

    The archive publishes a tree per day rather than an index to enumerate, but it does record when
    it last finished one, which is the only thing that says a day is complete rather than half
    written. Every repository in a group shares the pin, so one marker answers for all of them.
    """
    pin = pins[0]
    # Keep in sync with pacman_remote_repository's base URL, whose mirror this is rooted at.
    url = pin.mirror.rstrip("/") + "/last/lastsync"

    def lastsync() -> str:
        with urlopen(url, agent="tine-catalog") as response:
            synced = datetime.fromtimestamp(int(response.read().strip()), UTC)
        return synced.strftime("%Y/%m/%d")

    # An advance never moves a pin backwards.
    return max(with_retries("archive: lastsync", lastsync), pin.snapshot)


def _newest_debian_snapshot(pins: list[Pin]) -> str:
    """Return the newest timestamp that the Debian archive has published.

    snapshot.debian.org serves one tree per timestamp and lists all timestamps at the endpoint
    `/mr/timestamp/`. All pins in the group share one timestamp, so the function reads the mirror
    and the snapshot from the first pin.
    """
    pin = pins[0]
    # The mirror URL ends in `/archive/<archive>`, as `ARCHIVE_MIRROR` in
    # package_system/deb/rules.bzl does.
    root, found, archive = pin.mirror.rstrip("/").rpartition("/archive/")
    if not found:
        fail(f"{pin.name}: mirror {pin.mirror!r} is not a snapshot.debian.org /archive/ URL")
    # Keep the trailing slash. Without it, the archive redirects with status 308 to an `http://`
    # URL, and urllib follows the redirect.
    url = root + "/mr/timestamp/"

    def timestamps() -> str:
        with urlopen(url, agent="tine-catalog") as response:
            published = json.load(response)["result"].get(archive, [])
        # The archive lists a timestamp only after it has written the whole tree, so the newest
        # timestamp is complete. The Arch mirror needs a separate marker for that.
        offered = [stamp for stamp in published if isinstance(stamp, str)]
        if not offered:
            fail(f"archive: {url} lists no {archive} snapshots")
        return max(offered)

    # An advance never moves a pin backwards.
    return max(with_retries("archive: timestamps", timestamps), pin.snapshot)


def _advance_snapshots(checkout: _Checkout, catalog: str, selected: list[str], pin_file: Path) -> int:
    """Advance the selected mirror-pinned repositories to the newest snapshot their mirror offers.

    Advancing a pin without re-snapshotting the repository it belongs to would leave a base URL
    from one day composing package locations from another, so this stays inside the selection the
    caller is about to snapshot. Returns how many pins moved.
    """
    if not selected:
        return 0
    wanted = set(selected)
    advanced = 0
    for label, prefix, newest in (
        (RPM_REMOTE_REPOSITORY_LABEL, "rpmrepo", _newest_rpmrepo_snapshot),
        (RPM_REMOTE_REPOSITORY_LABEL, "koji", _newest_koji_compose),
        (PACMAN_REMOTE_REPOSITORY_LABEL, "archlinux", _newest_archive_snapshot),
        (DEB_REMOTE_REPOSITORY_LABEL, "debian", _newest_debian_snapshot),
    ):
        pinned = _pinned_repositories(catalog, label, prefix)
        advanced += _advance(checkout, pinned, wanted, newest, pin_file)
    if not advanced:
        # Asked for and not done is worth a line: every selected pin is either newest already or
        # shared with a repository outside the selection. The go.releases snapshot driver reports its
        # own advances.
        print("==> no repository pin advanced", file=sys.stderr)
    return advanced


@functools.cache
def _pin_key(target: str) -> str:
    """The key in pins.json of the pin that the go.releases `target` reads, from its metadata."""
    out = buck_output("uquery", "--json", "--output-attribute=^metadata$", target)
    return cast(str, json.loads(out)[target]["metadata"][PIN_GROUP])


def _advance_go_releases(checkout: _Checkout, go_releases: list[str], pin_file: Path) -> int:
    """Pin the newest patch release of every minor version for each selected go.releases target.

    Returns how many pins moved.
    """
    data = json.loads(pin_file.read_text(encoding="utf-8"))
    moved = 0
    for target in go_releases:
        print(f"==> advancing {_name_of(target)} (via {target}[advance])", file=sys.stderr)
        versions = json.loads(_run(f"{target}[advance]"))
        if data.get(_pin_key(target), {}).get("versions") != versions:
            _write_pin(checkout, pin_file, _pin_key(target), "versions", versions)
            moved += 1
    return moved


def _declared_signing_keys(repositories: list[str]) -> dict[str, str]:
    """Where each signing key the given repositories declare is fetched from, by fingerprint."""
    out = buck_output(
        "uquery",
        "--json",
        "--output-attribute=^signing_keys$",
        f"set({' '.join(repositories)})",
    )
    keys: dict[str, str] = {}
    for target, attributes in json.loads(out).items():
        for fingerprint, url in (attributes.get("signing_keys") or {}).items():
            if keys.setdefault(fingerprint, url) != url:
                fail(
                    f"catalog: {target} fetches key {fingerprint} from {url}, "
                    f"another repository from {keys[fingerprint]}"
                )
    return keys


def _crc24(data: bytes) -> int:
    """RFC 9580's CRC-24, the check an armored block ends with."""
    crc = 0xB704CE
    for byte in data:
        crc ^= byte << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= 0x1864CFB
    return crc & 0xFFFFFF


def armor(raw: bytes) -> str:
    """A binary public key as the armored block the keyring drivers import."""
    body = base64.b64encode(raw).decode("ascii")
    lines = [body[start : start + 64] for start in range(0, len(body), 64)]
    check = base64.b64encode(_crc24(raw).to_bytes(3, "big")).decode("ascii")
    return (
        "\n".join([ARMOR_HEADER.decode("ascii"), "", *lines, f"={check}", ARMOR_FOOTER.decode("ascii")])
        + "\n"
    )


def _fetch_signing_key(fingerprint: str, url: str) -> str:
    """One armored public key, normalized to end in exactly one newline."""
    print(f"==> fetching signing key {fingerprint}", file=sys.stderr)

    def fetch() -> bytes:
        with urlopen(url, agent="tine-catalog") as response:
            return response.read()

    raw = with_retries(f"key {fingerprint}", fetch)
    # rpm imports armored keys only, and a web key directory serves a key binary: armor those here,
    # so that the catalog holds one form. A binary keyring such as fedoraproject.org's fedora.gpg
    # starts the same way and is caught by the build's check that a file holds its declared key.
    if raw.startswith(ARMOR_HEADER):
        return raw.decode("ascii").rstrip("\n") + "\n"
    if raw[:1] and raw[0] in _PUBLIC_KEY_PACKET:
        return armor(raw)
    fail(f"catalog: {url} is not an OpenPGP public key, armored or binary")


def _signing_keys(catalog_dir: Path, repositories: list[str]) -> Iterator[tuple[Path, str]]:
    """Fetch the declared signing keys the catalog does not hold yet."""
    for fingerprint, url in sorted(_declared_signing_keys(repositories).items()):
        path = catalog_dir / SIGNING_KEY_DIRECTORY / (fingerprint + SIGNING_KEY_SUFFIX)
        if not path.exists():
            yield path, _fetch_signing_key(fingerprint, url)


def _snapshot(target: str, architecture: str) -> str:
    """One repository's current pure metadata, for one architecture.

    Keep the subtarget name in sync with `_snapshot_subtarget` in package/repository.bzl.
    """
    subtarget = f"{target}[snapshot.{architecture}]"
    print(f"==> snapshotting {_name_of(target)} for {architecture} (via {subtarget})", file=sys.stderr)
    return _run(subtarget)


def _resolve(target: str) -> str:
    """What one box is made of, for the architecture its lock target resolves."""
    box, architecture = _box_lock_parts(target)
    print(f"==> resolving {box} for {architecture} (via {target})", file=sys.stderr)
    return _run(target)


def _select_boxes(all_resolves: list[str], selected_boxes: list[str] | None) -> list[str]:
    """The lock targets of the selected boxes, every architecture of each."""
    if selected_boxes is None:
        return all_resolves
    duplicates = sorted({name for name in selected_boxes if selected_boxes.count(name) > 1})
    if duplicates:
        fail(f"catalog: box names selected more than once: {duplicates}")
    boxes = {_box_lock_parts(target)[0] for target in all_resolves}
    unknown = sorted(set(selected_boxes) - boxes)
    if unknown:
        fail(f"catalog: boxes {unknown} have no lock targets: unknown, or declaring no architectures")
    selected = set(selected_boxes)
    return [target for target in all_resolves if _box_lock_parts(target)[0] in selected]


def _repositories_for_locks(locks: list[str]) -> list[str]:
    """Remote repository targets that the given lock targets resolve against."""
    # A lock resolves against the repository universe of its release and nothing else. Its other
    # dependencies, such as its resolver box or the lock of its parent, can depend on the repositories of
    # another release. With --advance, snapshotting the repositories of the other release would move its
    # pins without re-resolving its locks.
    releases = f"kind('^_os_release$', deps(set({' '.join(locks)}), 1))"
    universes = f"kind('^_repository_universe$', deps({releases}, 1))"
    query = f"attrfilter(labels, '{REMOTE_REPOSITORY_LABEL}', deps({universes}))"
    return sorted(buck_output("uquery", query).split())


def _plan(
    catalog: str, selected_boxes: list[str] | None, go: bool
) -> tuple[Path, list[str], list[str], list[str]]:
    """Pick what to refresh.

    Without a selection, everything is refreshed. Selecting boxes also scopes the snapshotted
    repositories to those of the boxes' releases, so a partial refresh or verify never touches a
    repository outside the selection. `go` selects every go.releases target, alone or beside the
    selected boxes.
    """
    all_resolves = _targets_with_label(catalog, BOX_LOCK_LABEL)
    all_go_releases = _targets_with_label(catalog, GO_RELEASES_LABEL)
    if go and not all_go_releases:
        fail(f"catalog: no go.releases targets found in {catalog}")
    if selected_boxes is None and not go:
        resolves = all_resolves
        snapshots = _targets_with_label(catalog, REMOTE_REPOSITORY_LABEL)
        go_releases = all_go_releases
    else:
        resolves = [] if selected_boxes is None else _select_boxes(all_resolves, selected_boxes)
        snapshots = _repositories_for_locks(resolves) if resolves else []
        go_releases = all_go_releases if go else []
    targets = all_resolves + snapshots + all_go_releases
    if not targets:
        fail(f"catalog: no repository/box refresh targets found in {catalog}")
    return _catalog_directory(targets), snapshots, resolves, go_releases


def _regenerate(
    catalog_dir: Path, snapshots: list[str], resolves: list[str], go_releases: list[str]
) -> Iterator[tuple[Path, str]]:
    """Fetch keys, snapshot repositories and resolve boxes, yielding each result and where it belongs.

    Nothing is written here, so a verify regenerates through the same commands a refresh does and
    still leaves the checkout exactly as it found it.
    """
    yield from _signing_keys(catalog_dir, snapshots)

    served = _served_architectures(snapshots)
    for target in snapshots:
        for architecture in served[target]:
            yield (
                catalog_dir / _repository_lock_path(target, architecture),
                _snapshot(target, architecture),
            )

    for target in go_releases:
        print(f"==> snapshotting {_name_of(target)} (via {target}[snapshot])", file=sys.stderr)
        yield (
            catalog_dir / _go_releases_path(target),
            _run(f"{target}[snapshot]"),
        )

    for target in resolves:
        yield catalog_dir / _box_lock_path(target), _resolve(target)


def _commit(catalog_dir: Path, pin_file: Path | None) -> None:
    """Commit the refreshed catalog, pins, keys and snapshots alike.

    Scoped to the catalog directory rather than the files just written, because a repository
    snapshotted for the first time is not tracked yet. The pins.json of the catalog cell is outside
    that directory when the refresh covers another package.
    """
    paths = ["."] + ([str(pin_file.relative_to(catalog_dir, walk_up=True))] if pin_file is not None else [])
    if not commit_paths(catalog_dir, paths, "catalog: Refresh pinned snapshots and box locks"):
        print("==> the catalog is already up to date, nothing to commit", file=sys.stderr)


def _differences(committed: Path, regenerated: str, limit: int = 24) -> str:
    """What a regenerated file says that the committed one does not, bounded.

    A box lock has about a thousand lines, so a full diff of one is unreadable. The first lines of
    the diff are enough to name what changed.
    """
    if not committed.exists():
        return f"{committed}: not committed yet\n"
    expected = committed.read_text(encoding="utf-8").splitlines(keepends=True)
    actual = regenerated.splitlines(keepends=True)
    if expected == actual:
        return ""
    diff = difflib.unified_diff(expected, actual, fromfile=str(committed), tofile="regenerated", n=0)
    shown = list(itertools.islice(diff, limit))
    if len(shown) == limit:
        shown.append("... (truncated)\n")
    return "".join(shown)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="catalog")
    p.add_argument(
        "catalog",
        nargs="?",
        default=DEFAULT_CATALOG,
        help=f"catalog package to refresh (default: {DEFAULT_CATALOG})",
    )
    p.add_argument(
        "--box",
        action="append",
        help="only (re)resolve these boxes and snapshot the repositories of their releases; default: all",
    )
    p.add_argument(
        "--go",
        action="store_true",
        help="only refresh the go.releases targets, besides the boxes that --box selects",
    )
    p.add_argument(
        "--advance",
        action="store_true",
        help="first advance the selected repositories' pins to the newest snapshot their mirrors offer, "
        "and the selected go.releases pins to the newest patch release of every minor version from "
        "Go 1.21 on",
    )
    p.add_argument(
        "--verify",
        action="store_true",
        help="assert the committed catalog matches what the pinned resolvers produce (CI)",
    )
    p.add_argument(
        "--commit",
        action="store_true",
        help="commit the refreshed catalog",
    )
    args = p.parse_args(argv)
    if args.commit and args.verify:
        p.error("--verify leaves the checkout as it found it, so there is nothing to commit")
    if args.advance and args.verify:
        p.error("--verify checks the committed pins, so there is nothing to advance")
    catalog = _catalog_pattern(args.catalog)

    # Run nested commands from the project root so wrappers resolve consistently.
    with contextlib.chdir(buck_output("root", "--kind", "project")) as _:
        catalog_dir, snapshots, resolves, go_releases = _plan(catalog, args.box, args.go)
        # Lazy: nothing is snapshotted until the loop below asks, after the pins have moved.
        regenerated = _regenerate(catalog_dir, snapshots, resolves, go_releases)
        if not args.verify:
            checkout = _Checkout()
            # Every pinned target reads its pin from the catalog cell's pins.json, wherever the target is
            # declared.
            pin_file = package_directory(DEFAULT_CATALOG) / PINS
            moved = 0
            try:
                if args.advance:
                    moved = _advance_snapshots(checkout, catalog, snapshots, pin_file)
                    moved += _advance_go_releases(checkout, go_releases, pin_file)
                for path, content in regenerated:
                    checkout.write(path, content)
            except BaseException:
                print("==> the refresh failed; restoring the checkout", file=sys.stderr)
                checkout.restore()
                raise
            if args.commit:
                _commit(catalog_dir, pin_file if moved else None)
            return

        print("==> verifying the committed catalog matches", file=sys.stderr)
        stale = [report for path, content in regenerated if (report := _differences(path, content))]

    if stale:
        for report in stale:
            print(report, end="", file=sys.stderr)
        fail("catalog: the committed catalog is not what the pinned resolvers produce")


if __name__ == "__main__":
    main()
