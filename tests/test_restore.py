import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from immich_ctl.restore import build_plan, main


def upload_metadata(identity, owner, filename):
    return {
        "id": identity,
        "ownerId": owner,
        "originalFileName": filename,
        "fileCreatedAt": "2020-01-01T00:00:00Z",
        "fileModifiedAt": "2020-01-01T00:00:00Z",
    }


class RestorePlanTest(unittest.TestCase):
    def test_subset_checks_motion_and_distinguishes_album_dependencies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "archive"
            archive.mkdir()
            snapshot = root / "snapshot.json"
            selection = root / "selection.txt"
            owner, partner = str(uuid4()), str(uuid4())
            still, motion, other, shared = [str(uuid4()) for _ in range(4)]
            ready, partial, cross_account, empty = [str(uuid4()) for _ in range(4)]
            assets = []
            for identity, asset_owner in (
                (still, owner),
                (motion, owner),
                (other, owner),
                (shared, partner),
            ):
                content = identity.encode()
                assets.append(
                    {
                        "id": identity,
                        "owner_id": asset_owner,
                        "checksum_kind": "content",
                        "checksum": hashlib.sha1(content).hexdigest(),
                        "is_trashed": False,
                        "visibility": "hidden" if identity == motion else "timeline",
                        "live_photo_video_id": motion if identity == still else None,
                    }
                )
                if asset_owner == owner:
                    media = archive / f"{identity}.jpg"
                    media.write_bytes(content)
                    media.with_suffix(".jpg.json").write_text(
                        json.dumps(upload_metadata(identity, asset_owner, media.name))
                    )
            snapshot.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "checksum_algorithm": "sha1",
                        "account_id": owner,
                        "assets": assets,
                        "albums": [
                            {
                                "id": identity,
                                "name": name,
                                "asset_ids": members,
                                "users": [{"user_id": owner, "role": "owner"}],
                            }
                            for identity, name, members in (
                                (ready, "Same name", [still]),
                                (partial, "Same name", [still, other]),
                                (cross_account, "Shared", [still, shared]),
                                (empty, "Empty", []),
                            )
                        ],
                    }
                )
            )
            selection.write_text(still + "\n")
            plan = build_plan(archive, snapshot, {still})
            self.assertEqual(set(plan.originals), {still, motion})
            self.assertEqual(set(plan.albums), {ready})
            self.assertEqual(len(plan.deferred), 2)
            self.assertTrue(any(partner in row for row in plan.deferred))
            self.assertFalse(plan.problems)
            self.assertEqual(set(build_plan(archive, snapshot).albums), {ready, partial, empty})

            (archive / f"{motion}.jpg").write_bytes(b"damaged")
            self.assertFalse(build_plan(archive, snapshot, {still}).albums)
            with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                result = main(
                    [
                        "--archive",
                        str(archive),
                        "--snapshot",
                        str(snapshot),
                        "--asset-ids-file",
                        str(selection),
                    ]
                )
            self.assertEqual(result, 1)


class RestoreValidationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.archive = root / "archive"
        self.archive.mkdir()
        self.snapshot = root / "snapshot.json"
        self.selection = root / "ids.txt"
        self.owner, self.partner = str(uuid4()), str(uuid4())
        self.data = {
            "schema_version": 1,
            "checksum_algorithm": "sha1",
            "account_id": self.owner,
            "assets": [],
            "albums": [],
        }

    def add_asset(self, filename, content=b"original", **fields):
        identity = str(uuid4())
        asset = {
            "id": identity,
            "owner_id": self.owner,
            "checksum_kind": "content",
            "checksum": hashlib.sha1(content).hexdigest(),
            "is_trashed": False,
            "visibility": "timeline",
            **fields,
        }
        self.data["assets"].append(asset)
        original = self.archive / filename
        original.write_bytes(content)
        sidecar = original.with_name(original.name + ".json")
        sidecar.write_text(json.dumps(upload_metadata(identity, asset["owner_id"], filename)))
        return identity, original, sidecar

    def add_album(self, name, members, owner):
        identity = str(uuid4())
        self.data["albums"].append(
            {
                "id": identity,
                "name": name,
                "asset_ids": members,
                "users": [{"role": "owner", "user_id": owner}] if owner else [],
            }
        )
        return identity

    def plan(self, selection=None):
        self.snapshot.write_text(json.dumps(self.data))
        return build_plan(self.archive, self.snapshot, selection)

    def cli(self, *args):
        self.snapshot.write_text(json.dumps(self.data))
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            code = main(["--archive", str(self.archive), "--snapshot", str(self.snapshot), *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_album_recovery_requires_valid_uuid_before_apply(self):
        for option in ("--adopt-album", "--retry-pending-album"):
            with self.subTest(option=option), self.assertRaises(SystemExit) as stopped:
                self.cli(
                    "--apply",
                    "--config",
                    "destination.ini",
                    "--state",
                    "state.db",
                    option,
                    "invalid",
                )
            self.assertEqual(stopped.exception.code, 2)

    def test_cli_distinguishes_a_subset_from_full_restore(self):
        selected, _, _ = self.add_asset("a.jpg", b"selected")
        other, original, _ = self.add_asset("b.jpg", b"missing")
        self.add_asset("old.jpg", b"old", is_trashed=True)
        self.add_album("Selected", [selected], self.owner)
        self.add_album("Partial", [selected, other], self.owner)
        self.add_album("Only other", [other], self.owner)
        self.add_album("Also selected", [selected], self.owner)
        original.unlink()
        self.selection.write_text(selected + "\n")

        code, stdout, stderr = self.cli("--asset-ids-file", str(self.selection))
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn(f"Account {self.owner}: 1 checksum-verified originals", stdout)
        self.assertIn("'Selected'", stdout)
        self.assertIn("Deferred: Album 'Partial'", stdout)
        self.assertIn("2 sidecars outside the restore scope.", stdout.splitlines())
        self.assertIn("2 complete owned albums.", stdout.splitlines())
        self.assertIn("'Also selected'", stdout)
        self.assertNotIn("Only other", stdout)
        code, _, stderr = self.cli()
        self.assertEqual(code, 1)
        self.assertIn(f"Missing or invalid original for {other}: b.jpg", stderr)
        self.assertIn(f"unavailable members: {other}", stderr)

    def test_invalid_backup_entries_do_not_hide_later_valid_originals(self):
        repeated, repeated_path, side = self.add_asset("a.jpg", b"repeated")
        repeated_path.write_bytes(b"damaged")
        (self.archive / "a-copy.jpg.json").write_bytes(side.read_bytes())
        foreign, _, side = self.add_asset("b.jpg", b"wrong owner")
        side.write_text(json.dumps({"id": foreign, "ownerId": self.partner}))
        missing, _, side = self.add_asset("c.jpg", b"missing sidecar")
        side.unlink()
        (self.archive / "d.jpg.json").write_text("[]")
        (self.archive / "e.jpg.json").mkdir()
        good, original, side = self.add_asset("z.jpg")
        (self.archive / "f.jpg.json").symlink_to(side)
        plan = self.plan()
        self.assertEqual(plan.originals, {good: original})
        messages = "\n".join(plan.problems)
        for message in (
            f"Missing or invalid original for {repeated}: a-copy.jpg",
            f"Checksum mismatch for {repeated}: a.jpg",
            f"Sidecar owner mismatch for {foreign}",
            f"Missing usable sidecar for {missing}",
            "Invalid sidecar d.jpg.json",
            "Invalid sidecar path: e.jpg.json",
            "Invalid sidecar path: f.jpg.json",
        ):
            self.assertIn(message, messages)

    def test_unverified_checksums_symlinks_and_duplicate_bytes(self):
        first, _, _ = self.add_asset("a.jpg")
        second, _, _ = self.add_asset("b.jpg")
        external, _, _ = self.add_asset("c.jpg", b"external", checksum_kind="external_library")
        invalid, _, _ = self.add_asset("d.jpg", b"invalid", checksum=None)
        linked, original, _ = self.add_asset("e.jpg", b"link")
        target = original.with_suffix(".data")
        original.rename(target)
        original.symlink_to(target)
        plan = self.plan()
        self.assertEqual(set(plan.originals), {first, second})
        messages = "\n".join(plan.problems)
        self.assertIn(
            f"Identical content for {min(first, second)} and {max(first, second)}", messages
        )
        for identity in (external, invalid):
            self.assertIn(f"No verified content checksum in snapshot for {identity}", messages)
        self.assertIn(f"Missing or invalid original for {linked}: e.jpg", messages)

    def test_album_ownership_and_unresolved_members(self):
        member, original, _ = self.add_asset("member.jpg")
        unknown = str(uuid4())
        self.add_album("Unknown owner", [member], None)
        self.add_album("Foreign album", [member], self.partner)
        self.add_album("Missing member", [member, unknown], self.owner)
        ready = self.add_album("Owned album", [member], self.owner)
        plan = self.plan()
        self.assertEqual(plan.originals, {member: original})
        self.assertEqual(plan.albums, {ready: ("Owned album", [member])})
        self.assertFalse(plan.deferred)
        messages = "\n".join(plan.problems)
        self.assertIn("does not identify exactly one owner", messages)
        self.assertIn(f"unavailable members: {unknown}", messages)
        self.assertNotIn("Foreign album", messages)

    def test_preview_identifies_unusable_inputs(self):
        self.data = []
        self.assertIn("Expected a snapshot object.", self.cli()[2])
        self.archive = self.archive / "missing"
        self.assertIn(f"Archive directory does not exist: {self.archive}", self.cli()[2])

    def test_rejects_unsupported_snapshot_and_invalid_selections(self):
        foreign, _, _ = self.add_asset("foreign.jpg", owner_id=self.partner)
        trashed, _, _ = self.add_asset("trashed.jpg", is_trashed=True)
        still, _, _ = self.add_asset("still.jpg", live_photo_video_id=str(uuid4()))
        for selected in (set(), {foreign}, {trashed}):
            with self.subTest(selected=selected), self.assertRaisesRegex(ValueError, "only active"):
                self.plan(selected)
        with self.assertRaisesRegex(ValueError, f"motion asset .* for {still}"):
            self.plan({still})
        for version in (True, 2):
            with self.subTest(version=version):
                self.data["schema_version"] = version
                code, stdout, stderr = self.cli()
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn("Expected a schema version 1 immich-snapshot", stderr)

    def test_reports_unreadable_and_damaged_files_and_keeps_scanning(self):
        entries = sorted(
            (
                self.add_asset("a.jpg", b"one"),
                self.add_asset("b.jpg", b"two"),
                self.add_asset("c.jpg", b"three"),
            )
        )
        (unreadable, unreadable_path, _), (damaged, damaged_path, _), (good, good_path, _) = entries
        damaged_path.write_bytes(b"corrupted")
        open_path = Path.open

        def deny_original(path, *args, **kwargs):
            if path == unreadable_path:
                raise PermissionError("test denied read")
            return open_path(path, *args, **kwargs)

        with patch.object(Path, "open", deny_original):
            plan = self.plan()
        self.assertEqual(plan.originals, {good: good_path})
        messages = "\n".join(plan.problems)
        self.assertIn(f"Cannot read original for {unreadable}", messages)
        self.assertIn(f"Checksum mismatch for {damaged}", messages)

    def test_reports_a_repeated_snapshot_id(self):
        identity, _, _ = self.add_asset("a.jpg")
        self.data["assets"].append(self.data["assets"][0])
        code, stdout, stderr = self.cli()
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn(f"Snapshot repeats ID {identity}", stderr)

    def test_shared_motion_asset_accepts_verified_copies_and_skips_bad_candidates(self):
        motion, original, sidecar = self.add_asset("b-motion.mov", b"motion", visibility="hidden")
        first, _, _ = self.add_asset("b-still.jpg", b"first", live_photo_video_id=motion)
        second, _, _ = self.add_asset("c-still.jpg", b"second", live_photo_video_id=motion)
        album = self.add_album("Live Photos", [first, second], self.owner)
        (self.archive / "c-motion.mov").write_bytes(original.read_bytes())
        for name in ("a-motion", "c-motion"):
            (self.archive / f"{name}.mov.json").write_bytes(sidecar.read_bytes())
        (self.archive / "a-motion.mov").write_bytes(b"wrong content")

        plan = self.plan({first, second})
        self.assertEqual(plan.originals[motion], original)
        self.assertEqual(set(plan.originals), {first, second, motion})
        self.assertEqual(plan.albums[album][1], [first, second])
        self.assertFalse(plan.problems)

    def test_trashed_album_members_are_out_of_scope(self):
        active, _, _ = self.add_asset("active.jpg")
        trashed, original, sidecar = self.add_asset("trash.jpg", is_trashed=True)
        original.unlink()
        sidecar.unlink()
        mixed = self.add_album("Active and trashed", [active, trashed], self.owner)
        self.data["albums"][-1]["cover_asset_id"] = active
        empty = self.add_album("Trash only", [trashed], self.owner)
        self.data["albums"][-1]["cover_asset_id"] = trashed
        plan = self.plan()
        self.assertEqual(
            plan.albums, {mixed: ("Active and trashed", [active]), empty: ("Trash only", [])}
        )
        self.assertEqual(plan.covers, {mixed: active})
        self.assertFalse(plan.deferred)
        code, stdout, stderr = self.cli()
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("1 checksum-verified originals", stdout)
        self.assertIn("2 complete owned albums", stdout)
        self.assertEqual(stdout.count("Excluded 1 trashed album member."), 2)
        self.assertEqual(stdout.count("The saved cover is in trash."), 1)

    def test_trash_does_not_mask_missing_active_member(self):
        active, _, _ = self.add_asset("active.jpg")
        trash, _, _ = self.add_asset("trash.jpg", is_trashed=True)
        other, _, _ = self.add_asset("other.jpg", is_trashed=True)
        missing = str(uuid4())
        album = self.add_album("Mixed", [trash, active, missing, other], self.owner)
        plan = self.plan()
        self.assertIn(missing, " ".join(plan.problems))
        self.assertNotIn(album, plan.albums)
        self.assertEqual(
            plan.notices, [f"Album 'Mixed' ({album}): Excluded 2 trashed album members."]
        )

    def test_rejects_non_boolean_trash_flags_even_for_unalbumed_assets(self):
        identity, _, _ = self.add_asset("loose.jpg")
        asset = self.data["assets"][0]
        for flag in (None, 0, 1, "false"):
            with self.subTest(flag=flag):
                asset["is_trashed"] = flag
                code, stdout, stderr = self.cli()
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(f"{identity} must have a boolean is_trashed flag", stderr)

    def test_preview_rejects_a_checksum_match_when_required_sidecar_fields_are_unusable(self):
        _, _, sidecar = self.add_asset("still.jpg")
        metadata = json.loads(sidecar.read_bytes())
        for field in ("fileModifiedAt", "originalFileName"):
            with self.subTest(field=field):
                sidecar.write_text(json.dumps({k: v for k, v in metadata.items() if k != field}))
                code, _, error = self.cli()
                self.assertEqual(code, 1)
                self.assertIn("still.jpg.json", error)
        sidecar.write_text(json.dumps(metadata))
        self.data["assets"][0]["visibility"] = "locked"
        code, _, error = self.cli()
        self.assertEqual(code, 1)
        self.assertIn("snapshot visibility", error)

    def test_preview_chooses_copy_with_valid_upload_metadata(self):
        identity, original, sidecar = self.add_asset("a.jpg")
        (self.archive / "b.jpg").write_bytes(original.read_bytes())
        (self.archive / "b.jpg.json").write_bytes(sidecar.read_bytes())
        metadata = json.loads(sidecar.read_bytes())
        del metadata["fileModifiedAt"]
        sidecar.write_text(json.dumps(metadata))
        plan = self.plan()
        self.assertEqual(plan.originals, {identity: self.archive / "b.jpg"})
        self.assertFalse(plan.problems)

    def test_nested_live_motion_is_invalid(self):
        motion, _, _ = self.add_asset("end.mov", b"end", visibility="hidden")
        middle, _, _ = self.add_asset(
            "middle.mov", b"middle", visibility="hidden", live_photo_video_id=motion
        )
        self.add_asset("start.jpg", b"start", live_photo_video_id=middle)
        with self.assertRaisesRegex(ValueError, "Invalid Live Photo dependency"):
            self.plan()

    def test_invalid_album_metadata_does_not_hide_later_albums(self):
        blank = self.add_album(" ", [], self.owner)
        invalid = self.add_album("Bad", [], self.owner)
        self.data["albums"][-1]["description"] = 1
        valid = self.add_album("Good", [], self.owner)
        plan = self.plan()
        self.assertIn(valid, plan.albums)
        self.assertEqual(
            plan.problems,
            [f"Invalid album name for {blank}.", f"Invalid album description for {invalid}."],
        )

    def test_selection_counts_only_relevant_stacks_and_covers(self):
        first, _, _ = self.add_asset("a.jpg", b"a")
        second, _, _ = self.add_asset("b.jpg", b"b")
        third, _, _ = self.add_asset("c.jpg", b"c")
        fourth, _, _ = self.add_asset("d.jpg", b"d")
        for member in (first, second):
            self.add_album("With cover", [member], self.owner)
            self.data["albums"][-1]["cover_asset_id"] = member
        self.data["stacks"] = [
            dict(id=str(uuid4()), primary_asset_id=a, asset_ids=[a, b])
            for a, b in [(first, second), (third, fourth)]
        ]
        self.assertCountEqual(self.plan().covers.values(), [first, second])
        self.assertEqual(sum(row.startswith("Stack ") for row in self.plan({first}).deferred), 1)
        self.assertEqual(
            sum(row.startswith("Stack ") for row in self.plan({first, third}).deferred), 2
        )

    def test_trash_defers_stacks_and_foreign_members_fail(self):
        a, _, _ = self.add_asset("a.jpg", b"a", is_trashed=True)
        b, _, _ = self.add_asset("b.jpg", b"b", is_trashed=True)
        c, _, _ = self.add_asset("c.jpg", b"c")
        stack = str(uuid4())
        self.data["stacks"] = [dict(id=stack, primary_asset_id=a, asset_ids=[a, b])]
        plan = self.plan()
        self.assertEqual(plan.stacks, {})
        self.assertEqual(plan.deferred, [f"Stack {stack} includes trashed or unselected assets."])
        self.assertFalse(self.plan({c}).deferred)
        self.data["assets"][0]["owner_id"] = self.partner
        self.assertIn("foreign asset", self.cli()[2])

    def test_preview_reports_saved_covers_and_stacks(self):
        first, _, _ = self.add_asset("a.jpg", b"first")
        second, _, _ = self.add_asset("b.jpg", b"second")
        self.add_album("With cover", [first, second], self.owner)
        self.data["albums"][0]["cover_asset_id"] = second
        self.data["stacks"] = [
            {"id": str(uuid4()), "primary_asset_id": second, "asset_ids": [first, second]}
        ]
        code, stdout, stderr = self.cli()
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("1 complete owned albums", stdout)
        self.assertIn("1 saved album covers", stdout)
        self.assertIn("1 complete asset stacks", stdout)

    def test_preview_rejects_live_photo_that_would_hide_a_timeline_video(self):
        motion, _, _ = self.add_asset("motion.mov", b"video")
        still, _, _ = self.add_asset("still.jpg", b"photo", live_photo_video_id=motion)
        self.selection.write_text(still + "\n")
        for options in ((), ("--asset-ids-file", str(self.selection))):
            with self.subTest(options=options):
                code, _, error = self.cli(*options)
                self.assertEqual(code, 1)
                self.assertIn(f"timeline-visible motion asset {motion}", error)
        self.assertEqual(set(self.plan({motion}).originals), {motion})

    def test_invalid_recorded_snapshot_capture_time_fails_preview(self):
        identity, _, _ = self.add_asset("still.jpg", file_created_at="2020-01-01")
        code, _, error = self.cli()
        self.assertEqual(code, 1)
        self.assertIn(f"Invalid file_created_at in the snapshot for {identity}", error)
