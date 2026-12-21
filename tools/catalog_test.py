# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for the catalog refresher.

    buck test tine//tools:catalog-test

The gateway enumeration is stubbed, so advancing a pin is covered offline. Armoring a key is checked
against the dev box's gpg, and a failed refresh's rollback against a scratch checkout.
"""

import base64
import contextlib
import json
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import cast, override
from unittest import mock

import catalog

MIRROR = "https://mirror.test/v2/mirror/public/t9"

# What each fixture repository's manifest says it is pinned to, per architecture, in place of
# building the manifest: (target, architecture) -> snapshot id as the mirror spells it.
SERVED: dict[tuple[str, str], str] = {}


def pin(
    snapshot: str, name: str = "test.rolling", group: str = "test.rolling", **snapshots: str
) -> catalog.Pin:
    """A repository's pin as `_pinned_repositories` reads it, serving `snapshots` per architecture."""
    target = f"catalog//:{name}.repository"
    for architecture, served in snapshots.items():
        SERVED[(target, architecture)] = served
    return catalog.Pin(
        target=target,
        mirror=MIRROR,
        group=group,
        snapshot=snapshot,
        architectures=tuple(snapshots),
    )


def two_architectures(snapshot: str) -> catalog.Pin:
    """A pin whose mirror serves arm64 and x86_64, each under rpm's name for it."""
    return pin(
        snapshot,
        arm64=snapshot.replace("$basearch", "aarch64"),
        x86_64=snapshot.replace("$basearch", "x86_64"),
    )


def git(tracked: bool) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Stand in for the git commands that check whether the project's repository contains a pins.json.

    The project and the pins.json share a top level. check-ignore reports the pins.json as ignored when
    `tracked` is false.
    """

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        succeeds = command[1] == "rev-parse" or (command[1] == "check-ignore" and not tracked)
        return subprocess.CompletedProcess(command, 0 if succeeds else 1, "/project\n")

    return run


tracked_git = git(tracked=True)


class TestCheckout(unittest.TestCase):
    def test_puts_back_what_it_wrote_and_removes_what_it_created(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            existing = Path(scratch) / "BUCK"
            existing.write_text("pin = 1\n")
            created = Path(scratch) / "new.json"
            checkout = catalog._Checkout()
            checkout.write(existing, "pin = 2\n")
            checkout.write(existing, "pin = 3\n")
            checkout.write(created, "{}\n")
            checkout.restore()
            self.assertEqual(existing.read_text(), "pin = 1\n")
            self.assertFalse(created.exists())
            # Restored once, a second restore has nothing left to undo.
            existing.write_text("pin = 4\n")
            checkout.restore()
            self.assertEqual(existing.read_text(), "pin = 4\n")

    def test_restores_the_rest_when_one_file_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            gone = Path(scratch) / "gone" / "lock.json"
            gone.parent.mkdir()
            gone.write_text("old\n")
            kept = Path(scratch) / "BUCK"
            kept.write_text("old\n")
            checkout = catalog._Checkout()
            checkout.write(gone, "new\n")
            checkout.write(kept, "new\n")
            # A file where the directory was: nothing can be written back under it.
            gone.unlink()
            gone.parent.rmdir()
            gone.parent.write_text("")
            with self.assertRaises(OSError):
                checkout.restore()
            self.assertEqual(kept.read_text(), "old\n")


class Advance(unittest.TestCase):
    def advance(
        self, pins: dict[str, str], repositories: list[catalog.Pin], selected: set[str], tracked: bool = True
    ) -> dict[str, str]:
        """Run _advance() on a pins.json with the snapshots in `pins`, and return the snapshots it wrote.

        The stubbed mirror offers 2026/12/17 as the newest snapshot of every group.

        `tracked` says whether git reports the pins.json as part of the project's repository.
        """
        with (
            tempfile.TemporaryDirectory() as scratch,
            mock.patch.object(catalog.subprocess, "run", side_effect=git(tracked)),
        ):
            pin_file = Path(scratch) / "pins.json"
            data = {key: {"snapshot": snapshot} for key, snapshot in pins.items()}
            pin_file.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
            catalog._advance(catalog._Checkout(), repositories, selected, lambda _: "2026/12/17", pin_file)
            written = cast(dict[str, dict[str, str]], json.loads(pin_file.read_text()))
            return {key: pin["snapshot"] for key, pin in written.items()}

    def test_moves_each_group_by_its_key(self) -> None:
        # _advance() must move the pin of every group whose repositories are all selected, keyed by the
        # group in pins.json. Two groups on the same snapshot have one pin each, so only the group whose
        # repositories are all selected moves.
        repositories = [
            pin("2026/12/12", name="a.rolling.core", group="a.rolling"),
            pin("2026/12/12", name="a.rolling.extra", group="a.rolling"),
            pin("2026/12/12", name="b.rolling.core", group="b.rolling"),
        ]
        selected = {"catalog//:a.rolling.core.repository", "catalog//:a.rolling.extra.repository"}
        pins = self.advance({"a.rolling": "2026/12/12", "b.rolling": "2026/12/12"}, repositories, selected)
        self.assertEqual(pins, {"a.rolling": "2026/12/17", "b.rolling": "2026/12/12"})

    def test_leaves_a_group_that_the_refresh_covers_only_in_part(self) -> None:
        # A group with a repository outside the selection must keep its pin, because moving the pin moves
        # every repository of the group, and the refresh would not re-snapshot the one outside it.
        repositories = [
            pin("2026/12/12", name="a.rolling.core", group="a.rolling"),
            pin("2026/12/12", name="a.rolling.extra", group="a.rolling"),
        ]
        pins = self.advance(
            {"a.rolling": "2026/12/12"}, repositories, {"catalog//:a.rolling.core.repository"}
        )
        self.assertEqual(pins, {"a.rolling": "2026/12/12"})

    def test_refuses_a_pins_json_that_the_repository_does_not_track(self) -> None:
        # A project that uses tine's catalog reads the pins.json of its tine checkout, which its repository
        # doesn't track. _advance() must fail rather than move a pin in that file.
        repositories = [pin("2026/12/12", name="a.rolling.core", group="a.rolling")]
        with self.assertRaises(SystemExit):
            self.advance(
                {"a.rolling": "2026/12/12"},
                repositories,
                {"catalog//:a.rolling.core.repository"},
                tracked=False,
            )


class TestArmor(unittest.TestCase):
    def test_matches_the_reference_check_value(self) -> None:
        # CRC-24/OPENPGP's published check value for "123456789".
        self.assertEqual(catalog._crc24(b"123456789"), 0x21CF02)

    def test_wraps_a_binary_key_the_way_gpg_reads_it(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch) / "gnupg"
            home.mkdir(mode=0o700)
            gpg = ["gpg", "--homedir", str(home), "--batch", "--quiet"]
            subprocess.run(
                [
                    *gpg,
                    "--passphrase",
                    "",
                    "--pinentry-mode",
                    "loopback",
                    "--quick-generate-key",
                    "k",
                    "ed25519",
                ],
                check=True,
            )
            binary = subprocess.run([*gpg, "--export"], check=True, stdout=subprocess.PIPE).stdout
            subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "all"], check=True)
            armored = catalog.armor(binary)
            path = Path(scratch) / "key.asc"
            path.write_text(armored)
            shown = subprocess.run(
                [*gpg, "--show-keys", "--with-colons", str(path)],
                check=True,
                stdout=subprocess.PIPE,
                text=True,
            ).stdout
            listed = subprocess.run(
                [*gpg, "--list-keys", "--with-colons"], check=True, stdout=subprocess.PIPE, text=True
            ).stdout

        def fingerprint(colons: str) -> str:
            return next(line for line in colons.splitlines() if line.startswith("fpr:"))

        self.assertEqual(fingerprint(shown), fingerprint(listed))
        self.assertTrue(armored.startswith(catalog.ARMOR_HEADER.decode() + "\n\n"))
        self.assertTrue(armored.endswith(catalog.ARMOR_FOOTER.decode() + "\n"))
        body = "".join(line for line in armored.splitlines()[2:-2])
        self.assertEqual(base64.b64decode(body), binary)


class LockPaths(unittest.TestCase):
    def test_names_a_box_lock_by_box_and_architecture(self) -> None:
        self.assertEqual(
            catalog._box_lock_path("catalog//:fedora.rawhide.box.lock.x86_64"),
            Path("snapshot/box/fedora.rawhide.x86_64.json"),
        )

    def test_rejects_a_lock_target_of_something_that_is_no_box(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            catalog._box_lock_path("catalog//:fedora.rawhide.lock.x86_64")
        self.assertIn("is not a <name>.box.lock.<architecture> target", str(raised.exception))

    def test_names_a_repository_lock_by_repository_and_architecture(self) -> None:
        self.assertEqual(
            catalog._repository_lock_path("catalog//:arch.rolling.core.repository", "x86_64"),
            Path("snapshot/repo/arch.rolling.core.x86_64.json"),
        )

    def test_names_a_go_releases_snapshot_by_target(self) -> None:
        self.assertEqual(catalog._go_releases_path("catalog//:go.releases"), Path("snapshot/go/go.json"))

    def test_rejects_a_go_releases_target_without_its_suffix(self) -> None:
        with self.assertRaisesRegex(SystemExit, "does not end with '.releases'"):
            catalog._go_releases_path("catalog//:go")


class NewestRpmrepoSnapshot(unittest.TestCase):
    @override
    def setUp(self) -> None:
        # Where the tool would build a manifest, answer from the fixtures.
        patched = mock.patch.object(
            catalog,
            "_pinned_snapshot",
            side_effect=lambda pin, architecture: SERVED[(pin.target, architecture)],
        )
        patched.start()
        self.addCleanup(patched.stop)

    def enumerating(
        self, *snapshots: str
    ) -> contextlib.AbstractContextManager[mock.MagicMock | mock.AsyncMock]:
        """Stub the mirror, answering each series it is asked about with the next snapshot given."""
        return mock.patch.object(catalog, "_newest_snapshot", side_effect=snapshots)

    def test_moves_the_datestamp_and_keeps_the_placeholder(self) -> None:
        with self.enumerating("t9-x86_64-rolling-20260202"):
            newest = catalog._newest_rpmrepo_snapshot(
                [pin("t9-$basearch-rolling-20260101", x86_64="t9-x86_64-rolling-20260101")]
            )
        self.assertEqual(newest, "t9-$basearch-rolling-20260202")

    def test_enumerates_the_series_of_every_architecture(self) -> None:
        with self.enumerating(
            "t9-aarch64-rolling-20260202", "t9-x86_64-rolling-20260202"
        ) as newest_snapshot:
            catalog._newest_rpmrepo_snapshot([two_architectures("t9-$basearch-rolling-20260101")])
        self.assertEqual(
            [call.args[2] for call in newest_snapshot.call_args_list],
            ["t9-aarch64-rolling", "t9-x86_64-rolling"],
        )

    def test_refuses_architectures_on_different_days(self) -> None:
        with self.enumerating("t9-aarch64-rolling-20260201", "t9-x86_64-rolling-20260202"):
            with self.assertRaises(SystemExit) as raised:
                catalog._newest_rpmrepo_snapshot([two_architectures("t9-$basearch-rolling-20260101")])
        self.assertIn("one pin cannot advance to several snapshots", str(raised.exception))
        self.assertIn("(arm64) offers t9-aarch64-rolling-20260201", str(raised.exception))

    def test_refuses_repositories_on_different_days(self) -> None:
        shared = "t9-$basearch-rolling-20260101"
        with self.enumerating("t9-x86_64-rolling-20260201", "t9-x86_64-rolling-20260202"):
            with self.assertRaises(SystemExit) as raised:
                catalog._newest_rpmrepo_snapshot(
                    [
                        pin(shared, name="test.core", x86_64="t9-x86_64-rolling-20260101"),
                        pin(shared, name="test.extra", x86_64="t9-x86_64-rolling-20260101"),
                    ]
                )
        self.assertIn("one pin cannot advance to several snapshots", str(raised.exception))


KOJI = "https://koji.test/compose/rawhide"


def koji_index(*composes: str) -> str:
    """A koji compose directory's index, as Apache lists it."""
    return "".join(f'<a href="{compose}/">{compose}/</a>\n' for compose in composes)


class NewestKojiCompose(unittest.TestCase):
    def advance(self, pinned: str, files: dict[str, str]) -> str:
        """Advance a pin on `pinned` against koji serving `files`, by path below the compose directory."""
        compose_pin = catalog.Pin(
            target="catalog//:test.rolling.repository",
            mirror=KOJI,
            group="test.rolling",
            snapshot=pinned,
            architectures=("x86_64",),
        )
        with mock.patch.object(
            catalog, "_read_koji", side_effect=lambda what, url: files.get(url.removeprefix(KOJI + "/"))
        ):
            return catalog._newest_koji_compose([compose_pin])

    def test_moves_to_the_newest_finished_compose_of_its_series_and_type(self) -> None:
        files = {
            "": koji_index(
                "T-Rawhide-20260101.n.0",
                "T-Rawhide-20260102.n.0",
                "T-Rawhide-20260102.n.1",
                "T-Rawhide-20260103.n.0",
                "T-Rawhide-20260104.n.0",
                "T-Rawhide-20260105.n.0",
                "T-Rawhide-20260106.0",
                "T-Other-20260106.n.0",
                "latest-T-Rawhide",
            ),
            "T-Rawhide-20260102.n.0/STATUS": "FINISHED\n",
            "T-Rawhide-20260102.n.1/STATUS": "FINISHED_INCOMPLETE\n",
            "T-Rawhide-20260103.n.0/STATUS": "DOOMED\n",
            "T-Rawhide-20260104.n.0/STATUS": "STARTED\n",
            # 20260105 has no STATUS yet.
            "T-Rawhide-20260106.0/STATUS": "FINISHED\n",
            "T-Other-20260106.n.0/STATUS": "FINISHED\n",
        }
        self.assertEqual(self.advance("T-Rawhide-20260101.n.0", files), "T-Rawhide-20260102.n.1")

    def test_orders_respins_by_number(self) -> None:
        files = {
            "": koji_index("T-Rawhide-20260101.n.10", "T-Rawhide-20260101.n.9"),
            "T-Rawhide-20260101.n.10/STATUS": "FINISHED\n",
            "T-Rawhide-20260101.n.9/STATUS": "FINISHED\n",
        }
        self.assertEqual(self.advance("T-Rawhide-20260101.n.2", files), "T-Rawhide-20260101.n.10")

    def test_stays_without_a_newer_finished_compose(self) -> None:
        files = {
            "": koji_index("T-Rawhide-20260101.n.0", "T-Rawhide-20260102.n.0"),
            "T-Rawhide-20260101.n.0/STATUS": "FINISHED\n",
            "T-Rawhide-20260102.n.0/STATUS": "STARTED\n",
        }
        self.assertEqual(self.advance("T-Rawhide-20260101.n.0", files), "T-Rawhide-20260101.n.0")

    def test_refuses_a_pin_that_is_no_compose_id(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            self.advance("t9-$basearch-rolling-20260101", {"": koji_index()})
        self.assertIn("is not a koji compose ID", str(raised.exception))


class Plan(unittest.TestCase):
    def plan(self, boxes: list[str] | None, go: bool) -> tuple[list[str], list[str], list[str]]:
        labelled = {
            catalog.BOX_LOCK_LABEL: ["catalog//:fedora.box.lock.x86_64", "catalog//:arch.box.lock.x86_64"],
            catalog.REMOTE_REPOSITORY_LABEL: ["catalog//:fedora.repository", "catalog//:arch.repository"],
            catalog.GO_RELEASES_LABEL: ["catalog//:go.releases"],
        }
        with (
            mock.patch.object(
                catalog, "_targets_with_label", side_effect=lambda _catalog, label: labelled[label]
            ),
            mock.patch.object(
                catalog, "_repositories_for_locks", return_value=["catalog//:fedora.repository"]
            ),
            mock.patch.object(catalog, "_catalog_directory", return_value=Path("catalog")),
        ):
            _, snapshots, resolves, go_releases = catalog._plan("catalog//", boxes, go)
        return snapshots, resolves, go_releases

    def test_refreshes_everything_without_a_selection(self) -> None:
        self.assertEqual(
            self.plan(None, False),
            (
                ["catalog//:fedora.repository", "catalog//:arch.repository"],
                ["catalog//:fedora.box.lock.x86_64", "catalog//:arch.box.lock.x86_64"],
                ["catalog//:go.releases"],
            ),
        )

    def test_selecting_boxes_leaves_out_go_releases(self) -> None:
        self.assertEqual(
            self.plan(["fedora.box"], False),
            (["catalog//:fedora.repository"], ["catalog//:fedora.box.lock.x86_64"], []),
        )

    def test_go_alone_refreshes_only_go_releases(self) -> None:
        self.assertEqual(self.plan(None, True), ([], [], ["catalog//:go.releases"]))

    def test_go_with_boxes_refreshes_both(self) -> None:
        self.assertEqual(
            self.plan(["fedora.box"], True),
            (
                ["catalog//:fedora.repository"],
                ["catalog//:fedora.box.lock.x86_64"],
                ["catalog//:go.releases"],
            ),
        )


class GoReleases(unittest.TestCase):
    def test_regenerates_the_archives_of_the_pinned_releases(self) -> None:
        # The regenerate phase must run a go.releases target's [snapshot] sub-target,
        # so that the snapshot contains the archives of the pinned releases, and write the output to
        # the target's snapshot file.
        with (
            mock.patch.object(catalog, "_signing_keys", return_value=iter(())),
            mock.patch.object(catalog, "_served_architectures", return_value={}),
            mock.patch.object(catalog, "_run", return_value="{}\n") as run,
        ):
            regenerated = list(catalog._regenerate(Path("catalog"), [], [], ["catalog//:go.releases"]))
        self.assertEqual(regenerated, [(Path("catalog/snapshot/go/go.json"), "{}\n")])
        run.assert_called_once_with("catalog//:go.releases[snapshot]")

    def test_reads_the_pin_key_from_the_metadata(self) -> None:
        # go.releases records the key that pin_key() in package/pins.bzl makes of its name in its
        # `tine.pin` metadata. Check that _pin_key() returns the key from the metadata.
        target = "catalog//go:go.releases"
        out = json.dumps({target: {"metadata": {"tine.pin": target}}})
        catalog._pin_key.cache_clear()
        with mock.patch.object(catalog, "buck_output", return_value=out):
            self.assertEqual(catalog._pin_key(target), target)
        catalog._pin_key.cache_clear()

    def test_an_advance_writes_the_releases_into_pins_json(self) -> None:
        # _advance_go_releases() must run the [advance] sub-target and write the release list that it
        # prints into pins.json under the target's key, leaving the other pins as they are. A second run
        # that prints the same list must leave the file alone and report that nothing moved.
        with tempfile.TemporaryDirectory() as scratch:
            pin_file = Path(scratch) / "pins.json"
            pins = {"arch.rolling": {"snapshot": "2026/12/12"}, "go.releases": {"versions": ["go1.26.9"]}}
            pin_file.write_text(json.dumps(pins))
            with (
                mock.patch.object(catalog.subprocess, "run", side_effect=tracked_git),
                mock.patch.object(catalog, "_run", return_value='["go1.26.10", "go1.27.1"]\n') as run,
                mock.patch.object(catalog, "_pin_key", return_value="go.releases"),
            ):
                moved = catalog._advance_go_releases(
                    catalog._Checkout(), ["catalog//:go.releases"], pin_file
                )
                self.assertEqual(moved, 1)
                run.assert_called_once_with("catalog//:go.releases[advance]")
                self.assertEqual(
                    json.loads(pin_file.read_text()),
                    {
                        "arch.rolling": {"snapshot": "2026/12/12"},
                        "go.releases": {"versions": ["go1.26.10", "go1.27.1"]},
                    },
                )
                moved = catalog._advance_go_releases(
                    catalog._Checkout(), ["catalog//:go.releases"], pin_file
                )
                self.assertEqual(moved, 0)


if __name__ == "__main__":
    unittest.main()
