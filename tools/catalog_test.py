# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Tests for the catalog refresher.

    buck test tine//tools:catalog-test

The mirrors are stubbed, so advancing a pin is covered offline. Armoring a key is checked
against the dev box's gpg, and a failed refresh's rollback against a scratch checkout.
"""

import base64
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast
from unittest import mock

import catalog

MIRROR = "https://mirror.test"


def pin(snapshot: str, name: str = "test.rolling", group: str = "test.rolling") -> catalog.Pin:
    """A repository's pin as `_pinned_repositories` reads it."""
    return catalog.Pin(target=f"catalog//:{name}.repository", mirror=MIRROR, group=group, snapshot=snapshot)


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
        self, pins: dict[str, str], repositories: list[catalog.Pin], tracked: bool = True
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
            catalog._advance(catalog._Checkout(), repositories, lambda _: "2026/12/17", pin_file)
            written = cast(dict[str, dict[str, str]], json.loads(pin_file.read_text()))
            return {key: pin["snapshot"] for key, pin in written.items()}

    def test_moves_each_group_by_its_key(self) -> None:
        # _advance() must move the pin of every group, keyed by the group in pins.json. Two repositories
        # of one group share its pin, and a group that is on the newest snapshot keeps its pin.
        repositories = [
            pin("2026/12/12", name="a.rolling.core", group="a.rolling"),
            pin("2026/12/12", name="a.rolling.extra", group="a.rolling"),
            pin("2026/12/17", name="b.rolling.core", group="b.rolling"),
        ]
        pins = self.advance(
            {"a.rolling": "2026/12/12", "b.rolling": "2026/12/17", "c.rolling": "x"}, repositories
        )
        self.assertEqual(pins, {"a.rolling": "2026/12/17", "b.rolling": "2026/12/17", "c.rolling": "x"})

    def test_refuses_a_pins_json_that_the_repository_does_not_track(self) -> None:
        # A project that uses tine's catalog reads the pins.json of its tine checkout, which its repository
        # doesn't track. _advance() must fail rather than move a pin in that file.
        repositories = [pin("2026/12/12", name="a.rolling.core", group="a.rolling")]
        with self.assertRaises(SystemExit):
            self.advance({"a.rolling": "2026/12/12"}, repositories, tracked=False)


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
            self.advance("latest-T-Rawhide", {"": koji_index()})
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
            mock.patch.object(catalog, "package_directory", return_value=Path("catalog")),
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


class Update(unittest.TestCase):
    def test_refuses_a_key_that_pins_json_lacks(self) -> None:
        # `tine update fedora.rawhid` must fail and name the key before it moves or locks anything. A BUCK
        # file of the catalog that fails to load must keep Buck's error.
        with tempfile.TemporaryDirectory() as scratch:
            pin_file = Path(scratch) / "pins.json"
            pin_file.write_text(
                json.dumps({"fedora.rawhide": {"snapshot": "f46-$basearch-rawhide-20261212"}})
            )
            with (
                mock.patch.object(catalog, "_targets_with_label", return_value=[]) as query,
                mock.patch.object(catalog, "_plan") as plan,
            ):
                with self.assertRaisesRegex(SystemExit, "has no pin for fedora.rawhid"):
                    catalog._update(pin_file, ["fedora.rawhid"], [], commit=False)
                query.side_effect = subprocess.CalledProcessError(3, "buck2")
                with self.assertRaises(subprocess.CalledProcessError):
                    catalog._update(pin_file, ["fedora.rawhide"], [], commit=False)
            plan.assert_not_called()

    def test_locks_only_the_go_releases_of_a_package_whose_go_pins_move(self) -> None:
        # Moving only Go release pins changes no repository snapshot and no box lock. _update() must
        # then plan only the go.releases targets of the package, and lock every target when a
        # repository pin of the package is selected too.
        pins = {
            "fedora.rawhide": {"snapshot": "f46-$basearch-rawhide-20261212"},
            "go.releases": {"versions": []},
        }
        with tempfile.TemporaryDirectory() as scratch:
            pin_file = Path(scratch) / "pins.json"
            pin_file.write_text(json.dumps(pins))
            for keys, go in ((["go.releases"], True), ([], False)):
                with (
                    self.subTest(keys=keys),
                    mock.patch.object(
                        catalog, "_targets_with_label", return_value=["catalog//:go.releases"]
                    ),
                    mock.patch.object(catalog, "_pin_key", side_effect=catalog._name_of),
                    mock.patch.object(catalog, "_plan", return_value=(Path(scratch), [], [], [])) as plan,
                    mock.patch.object(catalog, "_regenerate", return_value=iter([])),
                    mock.patch.object(catalog, "_advance_snapshots", return_value=0),
                    mock.patch.object(catalog, "_advance_go_releases", return_value=0),
                ):
                    catalog._update(pin_file, keys, [], commit=False)
                    plan.assert_called_once_with("catalog//:", None, go)

    def test_pins_a_go_releases_target_without_a_pin(self) -> None:
        # A catalog declares go.releases before pins.json has a pin for it. `tine update go.releases` and
        # an update of every pin must both advance that target. Only the update of every pin also advances
        # the snapshot pins.
        pins = {"fedora.rawhide": {"snapshot": "f46-$basearch-rawhide-20261212"}}
        with tempfile.TemporaryDirectory() as scratch:
            pin_file = Path(scratch) / "pins.json"
            pin_file.write_text(json.dumps(pins))
            for keys, wanted in (
                (["go.releases"], None),
                ([], {"fedora.rawhide", "go.releases"}),
            ):
                plan = (Path(scratch), [], [], ["catalog//:go.releases"])
                with (
                    self.subTest(keys=keys),
                    mock.patch.object(
                        catalog, "_targets_with_label", return_value=["catalog//:go.releases"]
                    ),
                    mock.patch.object(catalog, "_pin_key", side_effect=catalog._name_of),
                    mock.patch.object(catalog, "_plan", return_value=plan),
                    mock.patch.object(catalog, "_regenerate", return_value=iter([])),
                    mock.patch.object(catalog, "_advance_snapshots", return_value=0) as snapshots,
                    mock.patch.object(catalog, "_advance_go_releases", return_value=1) as go,
                ):
                    catalog._update(pin_file, keys, [], commit=False)
                    if wanted is None:
                        snapshots.assert_not_called()
                    else:
                        self.assertEqual(snapshots.call_args.args[3], wanted)
                    self.assertEqual(go.call_args.args[1], ["catalog//:go.releases"])

    def test_an_update_of_every_pin_locks_the_root_package(self) -> None:
        # The catalog can contain repositories without a pin. An update of every pin must lock the whole
        # catalog, even when pins.json is empty, and commit it.
        with tempfile.TemporaryDirectory() as scratch:
            pin_file = Path(scratch) / "pins.json"
            pin_file.write_text("{}")
            with (
                mock.patch.object(catalog, "_targets_with_label", return_value=[]),
                mock.patch.object(catalog, "_plan", return_value=(Path(scratch), [], [], [])) as plan,
                mock.patch.object(catalog, "_regenerate", return_value=iter([])),
                mock.patch.object(catalog, "_advance_snapshots", return_value=0),
                mock.patch.object(catalog, "_commit") as commit,
            ):
                catalog._update(pin_file, [], [], commit=True)
            plan.assert_called_once_with("catalog//:", None, False)
            commit.assert_called_once_with(Path(scratch))

    def test_passes_the_pins_on(self) -> None:
        # `tine update` runs the catalog tool with the pins and --except. Check that main() passes both to
        # _update().
        with (
            mock.patch.object(catalog, "_update") as update,
            mock.patch.object(catalog, "package_directory"),
            mock.patch.object(catalog, "buck_output", return_value="."),
        ):
            catalog.main(["update", "fedora.rawhide", "--except", "arch.rolling"])
        self.assertEqual(update.call_args.args[1:], (["fedora.rawhide"], ["arch.rolling"], False))

    def test_leaves_the_excepted_pins_alone(self) -> None:
        # `tine update other` passes the pins of the update groups with --except. _update() must advance
        # every other pin, and fail on an excepted pin that pins.json lacks.
        pins = {
            "arch.rolling": {"snapshot": "2026/12/12"},
            "fedora.rawhide": {"snapshot": "f46-$basearch-rawhide-20261212"},
        }
        with tempfile.TemporaryDirectory() as scratch:
            pin_file = Path(scratch) / "pins.json"
            pin_file.write_text(json.dumps(pins))
            with (
                mock.patch.object(catalog, "_targets_with_label", return_value=[]),
                mock.patch.object(catalog, "_plan", return_value=(Path(scratch), [], [], [])),
                mock.patch.object(catalog, "_regenerate", return_value=iter([])),
                mock.patch.object(catalog, "_advance_snapshots", return_value=0) as snapshots,
            ):
                catalog._update(pin_file, [], ["fedora.rawhide"], commit=False)
                self.assertEqual(snapshots.call_args.args[3], {"arch.rolling"})
                with self.assertRaisesRegex(SystemExit, "has no pin for fedora.rawhid"):
                    catalog._update(pin_file, [], ["fedora.rawhid"], commit=False)
            # An update that excepts every pin it names locks and commits nothing.
            with (
                mock.patch.object(catalog, "_targets_with_label", return_value=[]),
                mock.patch.object(catalog, "_commit") as commit,
                mock.patch.object(catalog, "_plan") as plan,
            ):
                catalog._update(pin_file, ["arch.rolling"], ["arch.rolling"], commit=True)
            commit.assert_not_called()
            plan.assert_not_called()

    def test_a_failed_update_restores_the_pins_and_the_snapshots(self) -> None:
        # An update writes the moved pin and then the snapshots that it produces. When a later snapshot
        # fails, _update() must put pins.json and every written snapshot back as they were.
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            pin_file, written = root / "pins.json", root / "snapshot.json"
            pin_file.write_text('{"fedora.rawhide": {"snapshot": "old"}}')
            written.write_text("old\n")

            def regenerate(*_: object) -> Iterator[tuple[Path, str]]:
                yield written, "new\n"
                raise subprocess.CalledProcessError(1, "buck2")

            def advance(checkout: catalog._Checkout, *_: object) -> int:
                checkout.write(pin_file, '{"fedora.rawhide": {"snapshot": "new"}}')
                return 1

            with (
                mock.patch.object(catalog, "_targets_with_label", return_value=[]),
                mock.patch.object(catalog, "_plan", return_value=(root, [], [], [])),
                mock.patch.object(catalog, "_regenerate", side_effect=regenerate),
                mock.patch.object(catalog, "_advance_snapshots", side_effect=advance),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                catalog._update(pin_file, ["fedora.rawhide"], [], commit=False)
            self.assertEqual(pin_file.read_text(), '{"fedora.rawhide": {"snapshot": "old"}}')
            self.assertEqual(written.read_text(), "old\n")


class Lock(unittest.TestCase):
    def test_writes_what_the_pins_produce(self) -> None:
        # `tine lock` must write every regenerated file.
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            with (
                mock.patch.object(catalog, "_plan", return_value=(root, [], [], [])),
                mock.patch.object(catalog, "_regenerate", return_value=iter([(root / "a.json", "a\n")])),
            ):
                catalog._lock(None, False, check=False)
            self.assertEqual((root / "a.json").read_text(), "a\n")

    def test_check_fails_on_a_stale_file_and_writes_nothing(self) -> None:
        # `tine lock --check` must fail when a regenerated file differs from the committed one, name the
        # file, and leave the checkout as it was.
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / "a.json").write_text("old\n")
            stderr = io.StringIO()
            with (
                mock.patch.object(catalog, "_plan", return_value=(root, [], [], [])),
                mock.patch.object(catalog, "_regenerate", return_value=iter([(root / "a.json", "new\n")])),
                contextlib.redirect_stderr(stderr),
                self.assertRaisesRegex(SystemExit, "not what the pinned resolvers produce"),
            ):
                catalog._lock(None, False, check=True)
            self.assertIn(str(root / "a.json"), stderr.getvalue())
            self.assertEqual((root / "a.json").read_text(), "old\n")


if __name__ == "__main__":
    unittest.main()
