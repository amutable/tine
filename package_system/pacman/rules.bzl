# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""alpm repositories, pinned to the Arch Linux Archive."""

load("//package:pins.bzl", "pin_key", "pinned_snapshot")
load("//package:repository.bzl", "BASEARCH", "RepositoryPin", "declare_remote_repository")

PACKAGE_SYSTEM = "@tine//package_system/pacman:package_system"

# The Arch Linux Archive's dated trees, whose databases never change under a committed pin.
ARCHIVE_MIRROR = "https://archive.archlinux.org/repos"

def pacman_remote_repository(
    name: str,
    architectures: list[str],
    repository: str | None = None,
    baseurl: str | None = None,
    archive_mirror: str | None = None,
    pin_group: str | None = None,
    **kwargs,
) -> None:
    """Declare an alpm repository, optionally pinned to an Arch Linux Archive day.

    A rolling mirror serves a database that changes under the committed pin, so only the archive's
    dated trees keep a snapshot buildable. A repository with `archive_mirror` reads its day from the
    catalog's pins.json under the key that `pin_key()` makes of `pin_group`, by default its name without
    `.repository`.
    """

    # `arch.core.repository` serves `core.db`, unless the caller says otherwise.
    repository = repository or name.removesuffix(".repository").split(".")[-1]
    pin = None
    if archive_mirror != None:
        group = pin_key(pin_group or name.removesuffix(".repository"))
        archive_snapshot = pinned_snapshot(group)
        day = archive_snapshot.split("/")
        if len(day) != 3 or [len(part) for part in day] != [4, 2, 2] or not "".join(day).isdigit():
            fail("catalog//:pins.json pins {} to {!r}, which is not a YYYY/MM/DD archive day".format(group, archive_snapshot))
        pin = RepositoryPin(
            baseurl = "{}/{}/{}/os/{}".format(archive_mirror.rstrip("/"), archive_snapshot, repository, BASEARCH),
            group = group,
            metadata = {
                "archlinux.mirror": archive_mirror,
                "archlinux.repository": repository,
                "archlinux.snapshot": archive_snapshot,
            },
            # The end of the day: the tree holds what was published up to then.
            pinned_at = "{}-{}-{}T23:59:59Z".format(*day),
        )
    declare_remote_repository(
        name = name,
        what = "pacman_remote_repository",
        label = "tine:pacman-remote-repository",
        package_system = PACKAGE_SYSTEM,
        architectures = architectures,
        baseurl = baseurl,
        pin = pin,
        snapshot_spec = {"db": repository + ".db"},
        **kwargs,
    )
