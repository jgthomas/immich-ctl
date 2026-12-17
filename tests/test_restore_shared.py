"""Offline reconciliation and integrity checks."""

import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from immich_ctl.restore_apply import completion_digest, open_state, record
from immich_ctl.restore_shared import album_record, main, read_account


def uid():
    return str(uuid4())


class SharedTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.config = self.root / "plan.toml"
        self.config.write_text(
            "".join(
                f'[accounts.{label}]\nsnapshot="{label}.json"\nstate="{label}.db"\n'
                for label in "AB"
            )
        )
        self.a, self.b, self.x, self.y, self.mixed, self.empty, self.saved = [
            uid() for _ in range(7)
        ]
        self.dest = [uid(), uid()]
        self.target = [uid(), uid()]
        roles = [dict(user_id=self.a, role="owner"), dict(user_id=self.b, role="viewer")]
        self.assets = [
            dict(id=self.x, owner_id=self.a, is_trashed=False),
            dict(id=self.y, owner_id=self.b, is_trashed=False),
        ]
        self.albums = [
            dict(id=self.mixed, name="Same", users=roles, asset_ids=[self.x, self.y]),
            dict(id=self.empty, name="Same", users=roles, asset_ids=[]),
        ]
        self.write(0)
        self.write(1)

    def write(
        self, i, *, server="dest", origin="source", albums=None, assets=None, source=None, rows=None
    ):
        label = "AB"[i]
        snapshot = self.root / f"{label}.json"
        state = self.root / f"{label}.db"
        state.unlink(missing_ok=True)
        snapshot.write_text(
            json.dumps(
                dict(
                    account_id=source or [self.a, self.b][i],
                    server=origin,
                    assets=self.assets if assets is None else assets,
                    albums=self.albums if albums is None else albums,
                )
            )
        )
        with open_state(state, "identity", "legacy") as db:
            if rows is None:
                rows = [("asset", [self.x, self.y][i], self.target[i])]
                if i == 0:
                    rows.append(("album", self.empty, self.saved))
            for row in rows:
                record(db, *row)
            digest = completion_digest(
                db, server, self.dest[i], hashlib.sha256(snapshot.read_bytes()).hexdigest()
            )
            with db:
                db.execute(
                    "INSERT INTO restore_complete VALUES (?,?,?)", (server, self.dest[i], digest)
                )

    def preview(self, code=1):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            result = main(["--config", str(self.config)])
        message = out.getvalue() + err.getvalue()
        self.assertEqual(result, code, message)
        return message

    def test_cover_must_match_across_accounts(self):
        self.albums[0]["cover_asset_id"] = self.y
        self.write(0)
        self.assertIn("Conflicting snapshots", self.preview())
        self.write(1)
        self.assertIn("Restore cover from B", self.preview(0))
        self.albums[0]["cover_asset_id"] = uid()
        self.write(0)
        self.assertIn("not an album member", self.preview())

    def test_shared_identity_survives_individual_relationship_upgrade(self):
        snapshot = self.root / "A.json"
        state = self.root / "A.db"
        before = read_account("A", snapshot, state)
        with closing(sqlite3.connect(state)) as db:
            self.assertEqual(
                before.digest, db.execute("SELECT digest FROM restore_complete").fetchone()[0]
            )
        self.write(
            0,
            rows=[
                ("asset", self.x, self.target[0]),
                ("album", self.empty, self.saved),
                ("stack", uid(), uid()),
                ("cover", self.empty, self.saved),
            ],
        )
        after = read_account("A", snapshot, state)
        self.assertEqual(after.digest, before.digest)
        self.assertFalse(before.verified_covers)
        self.assertEqual(after.verified_covers, {self.empty})
        with closing(sqlite3.connect(state)) as db, db:
            db.execute("DELETE FROM restore_ids WHERE kind='stack'")
        self.assertIn("saved mappings differ", self.preview())

    def test_cover_marker_must_reference_mapped_album(self):
        self.write(
            0,
            rows=[
                ("asset", self.x, self.target[0]),
                ("album", self.empty, self.saved),
                ("cover", self.empty, uid()),
            ],
        )
        self.assertIn("Individual cover mapping differs", self.preview())

    def test_offline_read_only(self):
        before = {p: p.read_bytes() for p in self.root.iterdir()}
        result = self.preview(0)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.iterdir()})
        self.assertEqual(result.count("Album 'Same'"), 2)
        for text in [
            f"A: {self.a} -> {self.dest[0]}",
            f"B: {self.b} -> {self.dest[1]}",
            f"Reuse {self.saved} as A (0 members)",
            "Create as A (2 members)",
            "A: owner, 1 assets",
            "B: viewer, 1 assets (temporary editor needed)",
        ]:
            self.assertIn(text, result)
        self.assertEqual(result.count("temporary editor"), 1)

    def test_mappings_are_resolved_by_owner(self):
        self.assertNotIn(self.target[0], self.preview(0))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["--config", str(self.config), "--show-mappings"]), 0)
        for source, target in zip([self.x, self.y], self.target, strict=True):
            self.assertIn(f"{source} -> {target}", out.getvalue())
        self.assertIn("1 to create, 1 to reuse, 0 blocked", out.getvalue())

    def test_summary_counts_multiple_albums(self):
        mixed = dict(self.albums[0], id=uid())
        empty = dict(self.albums[1], id=uid())
        self.albums.extend([mixed, empty])
        self.write(
            0,
            rows=[
                ("asset", self.x, self.target[0]),
                ("album", self.empty, self.saved),
                ("album", empty["id"], uid()),
            ],
        )
        self.write(1)
        self.assertIn("Shared albums: 2 to create, 2 to reuse, 0 blocked.", self.preview(0))

    def test_state_opened_read_only(self):
        with patch("immich_ctl.restore_shared.sqlite3.connect", wraps=sqlite3.connect) as connect:
            self.preview(0)
        self.assertEqual(connect.call_count, 2)
        for call in connect.call_args_list:
            self.assertTrue(call.args[0].endswith("?mode=ro"))
            self.assertIs(call.kwargs["uri"], True)

    def test_invalid_config_diagnostics(self):
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            main([])
        self.assertIn("--config", err.getvalue())
        original = self.config.read_text()
        self.config.write_text(original.split("[accounts.B]")[0])
        self.assertIn("at least two", self.preview())
        self.config.write_text(original + 'unexpected="bad"')
        self.assertIn("snapshot and state paths", self.preview())
        self.config.write_text(original)
        for origin in ["", 1]:
            self.write(1, origin=origin)
            self.assertIn("Missing source server", self.preview())

    def test_valid_uuid_substitution_is_detected(self):
        with closing(sqlite3.connect(self.root / "A.db")) as db, db:
            db.execute("UPDATE restore_ids SET destination=? WHERE kind='asset'", (uid(),))
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["--config", str(self.config)]), 1)
        self.assertIn("saved mappings differ", err.getvalue())

    def test_all_blocked_albums_reported_even_after_private(self):
        private = dict(
            id="00000000-0000-4000-8000-000000000000",
            name="Private",
            users=[dict(user_id=self.a, role="owner")],
            asset_ids=[],
        )
        self.write(0, albums=[private, *self.albums])
        self.write(1, albums=[])
        result = self.preview()
        self.assertEqual(result.count("missing album in B"), 2)
        self.assertIn("0 to create, 0 to reuse, 2 blocked", result)

    def test_description_and_roles(self):
        roles = self.albums[0]["users"]
        with self.assertRaisesRegex(ValueError, "exactly one album owner"):
            album_record(dict(self.albums[0], users=[roles[0], dict(user_id=self.b, role="owner")]))
        self.assertEqual(
            album_record(dict(self.albums[0], description="sample")).description, "sample"
        )
        for invalid in [roles + roles, [*roles, dict(user_id=uid(), role="other")]]:
            with self.assertRaisesRegex(ValueError, "unknown role"):
                album_record(dict(self.albums[0], users=invalid))
        for fields in [dict(name=" "), dict(description=12)]:
            with self.assertRaisesRegex(ValueError, "metadata"):
                album_record(dict(self.albums[0], **fields))
        self.write(1, albums=[dict(self.albums[0], description="different"), self.albums[1]])
        self.assertIn("Conflicting snapshots", self.preview())

    def test_unknown_owner_is_blocked(self):
        self.write(0, albums=[])
        for album in self.albums:
            album["users"][0]["user_id"] = uid()
        self.write(1)
        self.assertIn("missing account", self.preview())

    def test_wrong_states(self):
        path = self.root / "B.db"
        for sql in [
            "DROP TABLE restore_complete",
            "DELETE FROM restore_complete",
            "UPDATE restore_ids SET destination='invalid'",
            "UPDATE restore_identity SET id='different'",
            "UPDATE restore_complete SET owner='other'",
            "UPDATE restore_complete SET server='other'",
        ]:
            with self.subTest(sql=sql):
                self.write(1)
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute(sql)
                self.preview()
        path.unlink()
        self.preview()
        self.assertFalse(path.exists())
        path.symlink_to(self.root / "A.db")
        self.assertIn("regular state", self.preview())

    def test_changed_snapshot(self):
        (self.root / "B.json").write_text((self.root / "A.json").read_text())
        self.assertIn("differ", self.preview())

    def test_mixed_servers(self):
        for kwargs in [dict(server="other"), dict(origin="other")]:
            self.write(1, **kwargs)
            self.assertIn("server", self.preview())

    def test_wrong_users(self):
        self.write(1, source=self.a, rows=[("asset", self.x, uid())])
        self.assertIn("Repeated source", self.preview())
        self.dest[1] = self.dest[0]
        self.write(1)
        self.assertIn("Repeated source", self.preview())
        self.dest[1] = self.a
        self.write(1)
        self.assertIn("overlaps", self.preview())

    def test_duplicate_destination(self):
        self.target[1] = self.target[0]
        self.write(1)
        self.assertIn("Repeated destination", self.preview())

    def test_missing_mappings(self):
        self.write(1, rows=[])
        self.assertIn("Incomplete", self.preview())
        self.write(1)
        self.write(0, rows=[("asset", self.x, self.target[0])])
        self.assertIn("unexpected individual", self.preview())

    def test_disagreement(self):
        self.write(1, albums=[dict(self.albums[0], asset_ids=[self.y]), self.albums[1]])
        self.assertIn("Conflicting snapshots", self.preview())
        self.write(1, albums=[])
        self.assertIn("missing album in B", self.preview())
        self.write(1, assets=[dict(self.assets[0], owner_id=uid()), self.assets[1]])
        self.assertIn("Conflicting asset", self.preview())

    def test_owner_id_case_matches_individual_restore(self):
        self.write(0, assets=[dict(self.assets[0], owner_id=self.a.upper()), self.assets[1]])
        self.preview(0)

    def test_distinct_assets_have_independent_checksums(self):
        for asset, letter in zip(self.assets, "ab", strict=True):
            asset.update(checksum_kind="content", checksum=letter * 40)
        self.write(0)
        self.write(1)
        self.preview(0)

    def test_shared_content_checksums(self):
        original = dict(self.assets[0], checksum_kind="content", checksum="a" * 40)
        self.write(0, assets=[original, self.assets[1]])
        self.write(1, assets=[dict(original, checksum="b" * 40), self.assets[1]])
        self.assertIn(f"Conflicting content checksum for {self.x}", self.preview())
        for kind, value in [
            ("content", "a" * 40),
            ("unavailable", None),
            ("external_library", "b" * 40),
            ("unverified", "c" * 40),
        ]:
            with self.subTest(kind=kind):
                foreign = dict(original, checksum_kind=kind, checksum=value)
                self.write(1, assets=[foreign, self.assets[1]])
                self.preview(0)

    def test_conflicting_trash_in_either_snapshot(self):
        for index in (0, 1):
            with self.subTest(trashed_by=index):
                self.write(0, assets=[self.assets[0], dict(self.assets[1], is_trashed=index == 0)])
                self.write(
                    1,
                    assets=[self.assets[0], dict(self.assets[1], is_trashed=index == 1)],
                    rows=[] if index == 1 else None,
                )
                self.assertIn(f"Conflicting trash status for {self.y}", self.preview())

    def test_trashed_viewer_contribution_reuses_owner_album(self):
        self.assets[1]["is_trashed"] = True
        self.albums[0]["cover_asset_id"] = self.y
        self.albums[1]["asset_ids"] = [self.y]
        target = uid()
        self.write(
            0,
            rows=[
                ("asset", self.x, self.target[0]),
                ("album", self.mixed, target),
                ("album", self.empty, self.saved),
            ],
        )
        self.write(1, rows=[])
        output = self.preview(0)
        self.assertIn(f"Reuse {target} as A (1 members)", output)
        self.assertIn(f"Reuse {self.saved} as A (0 members)", output)
        self.assertEqual(output.count("Note: Excluded 1 trashed album member."), 2)
        self.assertEqual(output.count("The saved cover is in trash."), 1)
        self.assertNotIn("Restore cover", output)
        self.assertNotIn("temporary editor needed", output)

    def test_active_contributor_missing_mapping_is_blocked(self):
        self.write(1, assets=[], rows=[])
        self.assertIn(f"  Blocked: unavailable asset {self.y}\n", self.preview())

    def test_selection_after_both_blocked_and_ready_albums(self):
        blocked, ready, selected = sorted([uid(), uid(), uid()])
        self.albums = [
            dict(self.albums[0], id=blocked, asset_ids=[uid()]),
            dict(self.albums[0], id=ready),
            dict(self.albums[0], id=selected),
        ]
        self.write(0, rows=[("asset", self.x, self.target[0])])
        self.write(1)
        args = ["--config", str(self.config), "--album-id", selected]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(args), 0)
        self.assertIn(f"({selected})", output.getvalue())
        self.assertNotIn(ready, output.getvalue())
        self.assertNotIn(blocked, output.getvalue())
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as error:
            self.assertEqual(main([*args, "--album-id", ready, "--album-id", self.empty]), 1)
        self.assertIn(f"Unknown or private source album: {self.empty}", error.getvalue())

    def test_blockers(self):
        self.assets[1]["is_trashed"] = True
        self.write(0)
        self.write(1, rows=[])
        self.assertIn("unexpected individual album mapping", self.preview())
        self.albums[0]["users"].append(dict(user_id=uid(), role="editor"))
        self.write(0)
        self.write(1, rows=[])
        self.assertIn("missing account", self.preview())

    def test_nonparticipant_and_private(self):
        private = dict(
            id=uid(), name="Private", users=[dict(user_id=self.a, role="owner")], asset_ids=[self.x]
        )
        self.write(0, albums=self.albums + [private])
        self.assertNotIn("Private", self.preview(0))
        private["asset_ids"] = [self.y]
        self.write(0, albums=self.albums + [private])
        self.assertIn("non-participant", self.preview())

    def test_invalid_roles_and_metadata(self):
        roles = self.albums[0]["users"]
        for changes in [
            dict(users=roles + roles),
            dict(users=[]),
            dict(users=[*roles, dict(user_id=uid(), role="other")]),
            dict(name=" "),
            dict(name=2),
            dict(description=22),
        ]:
            self.write(0, albums=[dict(self.albums[0], **changes)])
            self.preview()

    def test_cli_apply_requires_separate_progress_and_explicit_options(self):
        args = ["--config", str(self.config)]
        for flags in [
            ["--apply"],
            ["--state", "out.db"],
            ["--allow-temporary-editor"],
            ["--confirm-viewer", self.saved, self.b],
            ["--retry-pending-album", self.empty],
            ["--adopt-album", self.saved],
        ]:
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(args + flags)
        with (
            patch("immich_ctl.restore_shared.apply_shared") as apply,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            for path in [self.config, self.root / "A.db", self.root / "B.json"]:
                self.assertEqual(main(args + ["--apply", "--state", str(path)]), 1)
            self.assertEqual(main(args), 0)
            apply.assert_not_called()

    def test_apply_resolves_destinations_and_skips_blocked_plans(self):
        self.config.write_text(
            self.config.read_text().replace(
                'snapshot="A.json"', 'snapshot="A.json"\ndestination="account.ini"'
            )
        )
        state = self.root / "shared.sqlite"
        args = [
            "--config",
            str(self.config),
            "--apply",
            "--state",
            str(state),
            "--allow-temporary-editor",
            "--adopt-album",
            self.saved,
        ]
        with (
            patch("immich_ctl.restore_shared.apply_shared") as apply,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(args), 0)
            users, plan, *params = apply.call_args.args
            self.assertFalse(apply.call_args.kwargs["quiet"])
            self.assertEqual(users[self.a].config, self.root / "account.ini")
            self.assertEqual(params, [state, True, self.saved, None])
            self.assertEqual(len(users[self.a].digest), 64)
            self.assertNotEqual(users[self.a].digest, users[self.b].digest)
            self.assertEqual(plan[self.mixed].album.owner, self.a)
            self.assertEqual(plan[self.empty].existing, self.saved)
            self.assertEqual(plan[self.mixed].contributions[self.b], [(self.y, self.target[1])])
            self.assertEqual(main(args[:-2] + ["--quiet", "--retry-pending-album", self.mixed]), 0)
            self.assertTrue(apply.call_args.kwargs["quiet"])
            self.assertEqual(apply.call_args.args[-2:], (None, self.mixed))
            self.assertEqual(main(args[:-2] + ["--confirm-viewer", self.saved, self.b]), 0)
            self.assertEqual(apply.call_args.kwargs["confirm_viewer"], [self.saved, self.b])
            self.write(1, albums=[])
            self.assertEqual(main(args), 1)
            self.assertEqual(apply.call_count, 3)

    def test_selection_skips_nonparticipant_without_changing_roles(self):
        external = uid()
        self.assets.append(dict(id=external, owner_id=uid(), is_trashed=False))
        self.albums[0]["asset_ids"].append(external)
        self.write(0)
        self.write(1)
        self.assertIn("non-participant", self.preview())
        args = ["--config", str(self.config), "--album-id"]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(args + [self.empty]), 0)
        self.assertIn(self.empty, output.getvalue())
        self.assertNotIn(self.mixed, output.getvalue())
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(args + [self.mixed]), 1)
            self.assertEqual(main(args + [uid()]), 1)

    def test_invalid_config(self):
        for value in ["", "[accounts]", "accounts=2", "[accounts.a]\n[accounts.b]", "[accounts"]:
            self.config.write_text(value)
            self.preview()
