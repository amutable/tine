# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""The conventional Fedora distribution declaration."""

load("//:settings.bzl", "SETTINGS")
load("//box:defs.bzl", "box")
load("//distribution:defs.bzl", "distribution")
load("//package:buildroot.bzl", "buildroot")
load("//package:manager.bzl", "package_manager")
load("//package:pins.bzl", "has_pin", "pin_key", "pinned_snapshot")
load("//package:release.bzl", "os_release")
load("//package:repository.bzl", "BASEARCH", "RepositoryPin", "repository_universe")
load("//package_system/rpm:rules.bzl", "PACKAGE_SYSTEM", "rpm_remote_repository")
load("//platform:architecture.bzl", "architecture")

_FEDORA_KEY_URL = "https://src.fedoraproject.org/rpms/fedora-repos/raw/rawhide/f/RPM-GPG-KEY-fedora-{}-primary"

# Fedora's per-release signing key fingerprints, as fedora-repos ships them, e.g.:
#   gpg --show-keys --with-fingerprint /etc/pki/rpm-gpg/RPM-GPG-KEY-fedora-46-primary
# cross-check them against https://fedoraproject.org/security/ when adding them
_FEDORA_SIGNING_KEYS = {
    "44": "36F612DCF27F7D1A48A835E4DBFCF71C6D9F90A6",
    "45": "4F50A6114CD5C6976A7F1179655A4B02F577861E",
    "46": "D924B10D3E810DABDD8B56B596E7E91491211FCE",
    "47": "B2E766FA50CA6FA2D5ED06FC09D879E09488FB64",
}

def _signing_keys(*versions) -> dict[str, str]:
    """The `signing_keys` for a repository signed with the named Fedora releases' keys."""
    for version in versions:
        if version not in _FEDORA_SIGNING_KEYS:
            fail("no Fedora {} signing key is known; add its fingerprint to distribution/fedora.bzl".format(version))
    return {_FEDORA_SIGNING_KEYS[version]: _FEDORA_KEY_URL.format(version) for version in versions}

_FEDORA_PACKAGE_SETS = {
    "bootable": [
        "bash",
        "coreutils",
        "dbus-broker",
        "fedora-release",
        "kernel-core",
        "systemd",
        "systemd-udev",
        "util-linux",
    ]
    # systemd 263 ships the boot loader and stubs of every EFI architecture as noarch
    # packages everywhere; all of them provide s-b-unsigned, so we need to be specific.
    + architecture.select({
        "arm64": ["systemd-boot-unsigned-aa64"],
        "x86_64": ["systemd-boot-unsigned-x64"],
    }),
    "buildroot": ["@buildsys-build"],
    "initrd": [
        "bash",
        "kmod",
        # avoid full libcurl, not necessary for imds
        "libcurl-minimal",
        "systemd",
        "systemd-imds",
        "systemd-networkd",
        "systemd-udev",
        "veritysetup",
    ],
}

def _merge_package_sets(
    defaults: dict[str, list[str] | Select],
    overrides: dict[str, list[str]],
) -> dict[str, list[str] | Select]:
    package_sets = dict(defaults)
    package_sets.update(overrides)
    return package_sets

# The root box of a Fedora release contains the packages that resolve, verify and install a box.
# tine//distribution:tools.box contains everything else.
_FEDORA_ROOT_PACKAGES = [
    "coreutils",
    "python3-createrepo_c",
    "python3-libdnf5",
    # The rpm drivers define rpm macros through the rpm module.
    "python3-rpm",
    "rpm",
    # A relaxed box binds the host's /run, and nss-systemd reads the caller's identity from the host's
    # UserDB services there. Without libnss_systemd, getpwuid() cannot find a systemd-homed caller, and
    # ssh-keygen aborts.
    "systemd-libs",
]

def _check_name(name: str, family: str, version: str) -> None:
    expected = "{}.{}".format(family, version)
    if name != expected:
        fail("{} release name must be {!r}".format(family, expected))

# Fedora's koji, which keeps the composes of each version in a directory of that name.
_KOJI_COMPOSES = "https://kojipkgs.fedoraproject.org/compose"

def _koji_pin(group: str, koji_compose: str, proxy: str | None) -> RepositoryPin:
    """Pin the Everything repository of the compose in `koji_compose` that pins.json names under `group`.

    The compose ID must be `<series>-<YYYYMMDD>[.<type>].<respin>`. Keep that in sync with
    `_KOJI_COMPOSE_ID` in tools/catalog.py, which advances it.

    koji deletes a compose after two weeks, so `proxy` can name a distro-snapshot cache, which serves
    and keeps https://<host>/<path> as <proxy>/<host>/<path>. Builds and locks then fetch from the
    proxy, while refresh-catalog --advance still asks koji, as the proxy refuses the files that change.
    """
    if proxy != None and not koji_compose.startswith("https://"):
        fail("fedora.release takes a proxy only for an https:// koji_compose: {}".format(group))
    compose = pinned_snapshot(group)
    series, _, stamp = compose.rpartition("-")
    date, _, rest = stamp.partition(".")
    respin = rest.rpartition(".")[2]
    if not series or len(date) != 8 or not date.isdigit() or not respin.isdigit():
        fail("catalog//:pins.json pins {} to {!r}, which is not a koji compose ID".format(group, compose))
    tree = "{}/{}/compose/Everything/{}/os/".format(koji_compose.rstrip("/"), compose, BASEARCH)
    if proxy != None:
        tree = proxy.rstrip("/") + "/" + tree.removeprefix("https://")
    return RepositoryPin(
        baseurl = tree,
        group = group,
        metadata = {"koji.mirror": koji_compose, "koji.snapshot": compose},
    )

def _release(
    name: str,
    version: str,
    architectures: list[str],
    signing_keys: dict[str, str],
    baseurl: str | None = None,
    rpmrepo_mirror: str | None = None,
    koji_compose: str | None = None,
    proxy: str | None = None,
    package_set_overrides: dict[str, list[str]] = {},
    additional_repositories: list[str] = [],
    repository_priorities: dict[str, int] = {},
    resolver_box: str | None = None,
    visibility: list[str] | None = None,
) -> None:
    """Declare the conventional Fedora release target bundle.

    `signing_keys` is stated rather than derived from `version`, as some releases (in particular rawhide)
    have multiple active trusted keys.

    The release is pinned to the Everything repository of a dated compose in the koji directory
    `koji_compose`, by default Fedora's directory of `version`, such as
    https://kojipkgs.fedoraproject.org/compose/rawhide. A released version's directory only holds its
    final compose; a branched one's nightly composes are in .../compose/branched. The repository is
    fetched through the distro-snapshot `proxy` if given. A `baseurl` instead takes that repository
    unpinned.
    """
    _check_name(name, "fedora", version)
    pin = None
    if baseurl != None:
        if rpmrepo_mirror != None or koji_compose != None:
            fail("fedora.release takes a baseurl or a pin, not both: {}".format(name))
        if has_pin(pin_key(name)):
            fail("fedora.release: catalog//:pins.json pins {}, but it takes a baseurl".format(name))
    elif rpmrepo_mirror == None or koji_compose != None:
        # With both, rpm_remote_repository refuses the pin next to rpmrepo_mirror.
        pin = _koji_pin(pin_key(name), koji_compose or "{}/{}".format(_KOJI_COMPOSES, version), proxy)
    if proxy != None and pin == None:
        fail("fedora.release takes a proxy only for a koji compose: {}".format(name))

    rpm_remote_repository(
        name = name + ".repository",
        architectures = architectures,
        baseurl = baseurl,
        rpmrepo_mirror = rpmrepo_mirror,
        pin_group = name,
        pin = pin,
        signing_keys = signing_keys,
    )
    repository_universe(
        name = name + ".repositories",
        target_compatible_with = distribution.serves(name, architectures),
        package_system = PACKAGE_SYSTEM,
        # The additional repositories are part of the release, not just of installs from it. An
        # box resolves against the universe and nothing else, so leaving them out would stop a
        # release from building with the tools it ships: an image running a systemd from one of
        # these has to be assembled by the matching ukify and repart, which live in the same place.
        required_repositories = [":" + name + ".repository"] + additional_repositories,
    )
    distribution.new(name = name + ".distribution", architectures = architectures, visibility = visibility)
    os_release(
        name = name + ".release",
        target_compatible_with = distribution.serves(name, architectures, in_box = True),
        box = ":" + name + ".box",
        repository_universe = ":" + name + ".repositories",
        package_sets = _merge_package_sets(_FEDORA_PACKAGE_SETS, package_set_overrides),
        visibility = visibility,
    )
    box.new(
        name = name + ".box",
        architectures = architectures,
        packages = _FEDORA_ROOT_PACKAGES,
        release = ":" + name + ".release",
        repository_universe = ":" + name + ".repositories",
        root = True,
        resolver_box = resolver_box,
        visibility = visibility,
    )
    # A local repository in SETTINGS.package_manager can contain packages that the buildroot builds. Buck
    # fails with a dependency cycle if the buildroot installs packages with a package manager that contains
    # the repository.
    package_manager(
        name = name + ".buildroot.package-manager",
        target_compatible_with = distribution.serves(name, architectures, in_box = True),
        release = ":" + name + ".release",
        repository_priorities = repository_priorities,
        visibility = visibility,
    )
    package_manager(
        name = name + ".package-manager",
        target_compatible_with = distribution.serves(name, architectures, in_box = True),
        base = ":" + name + ".buildroot.package-manager",
        additional_repositories = SETTINGS.package_manager.additional_repositories,
        visibility = visibility,
    )
    buildroot(
        name = name + ".buildroot",
        target_compatible_with = distribution.serves(name, architectures, in_box = True),
        # rpmbuild and dnf run chrooted in the buildroot. Outside of the chroot, a buildroot action only needs
        # Python and the package system, and the root box contains both. The buildroot doesn't depend on the
        # tools box, so the tools box can install a package that the buildroot builds.
        box = ":" + name + ".box",
        incoming_transition = ":" + name + ".distribution",
        package_manager = ":" + name + ".buildroot.package-manager",
        package_set = "buildroot",
        visibility = visibility,
    )

fedora = struct(
    release = _release,
    signing_keys = _signing_keys,
)
