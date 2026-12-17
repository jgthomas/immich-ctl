import base64
import io
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from uuid import uuid4

from immich_ctl.album import AlbumClient, PermissionRejected
from immich_ctl.config import ConfigError
from immich_ctl.folder_validate import ValidationError
from immich_ctl.restore_shared import Account, Album, PlannedAlbum, main
from immich_ctl.restore_shared_apply import add_assets, apply_shared, verify_assets
from tests.restore_faults import full_at


def uid():
    return str(uuid4())


class SharedApplyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "shared.sqlite"
        self.a, self.b, self.old, self.new, self.source, self.target = [uid() for _ in range(6)]
        self.users = {}
        self.clients = {}
        self.writes = []
        self.cover = None
        self.created = False
        self.members = set()
        self.roles = {}
        self.ignore_add = False
        self.lose_creation = False
        self.fail_add = False
        self.fail_demote = False
        for label, source in [("A", self.a), ("B", self.b)]:
            config = self.state.parent / f"{label}.ini"
            config.write_text(f"[immich]\nserver=https://example.org\napi_key={label}\n")
            self.users[source] = Account(
                label,
                source,
                uid(),
                "source",
                "https://example.org/api",
                {},
                {},
                {},
                {},
                uid(),
                config,
            )
            client = Mock()
            client.read.side_effect = lambda path, s=source: self.read(s, path)
            client.request.side_effect = lambda method, path, data, s=source: self.write(
                s, method, path, data
            )
            self.clients[source] = client
        self.roles[self.users[self.a].destination] = "owner"
        self.viewer = self.users[self.b].destination
        self.users[self.b].inventory[self.old] = dict(checksum="00" * 20, visibility="timeline")
        self.plan = {
            self.source: PlannedAlbum(
                Album("Trip", None, self.a, {self.a: "owner", self.b: "viewer"}, {self.old}),
                None,
                {self.b: [(self.old, self.new)]},
            )
        }
        self.asset = dict(
            id=self.new,
            ownerId=self.viewer,
            isTrashed=False,
            visibility="timeline",
            libraryId=None,
            checksum=base64.b64encode(bytes(20)).decode(),
        )
        self.client_factory = self.enterContext(
            patch(
                "immich_ctl.restore_shared_apply.AlbumClient",
                side_effect=lambda server, key, timeout: self.clients[
                    {"A": self.a, "B": self.b}[key]
                ],
            )
        )
        self.enterContext(
            patch(
                "immich_ctl.restore_shared_apply.search_assets",
                side_effect=self.search,
            )
        )

    def search(self, client, target):
        self.assertIs(client, self.clients[self.a])
        self.assertEqual(target, self.target)
        return [{"id": k} for k in self.members]

    def album(self):
        return dict(
            id=self.target,
            albumName="Trip",
            albumThumbnailAssetId=self.cover,
            hasSharedLink=False,
            description=self.plan[self.source].album.description,
            albumUsers=[dict(user=dict(id=u), role=r) for u, r in self.roles.items()],
        )

    def read(self, source, path):
        if path == "/users/me":
            return dict(id=self.users[source].destination)
        if path == "/assets/" + self.new:
            self.assertEqual(source, self.b)
            return self.asset
        self.assertEqual(source, self.a)
        if path == "/albums?isOwned=true":
            return [self.album()] if self.created else []
        self.assertEqual(path, "/albums/" + self.target)
        self.assertTrue(self.created)
        return self.album()

    def write(self, source, method, path, data):
        self.writes.append((source, method, path, data))
        if path == "/albums":
            self.assertEqual((source, method), (self.a, "POST"))
            self.assertEqual(
                data,
                dict(
                    albumName="Trip",
                    description=self.plan[self.source].album.description,
                    assetIds=[],
                ),
            )
            self.assertFalse(self.created)
            self.created = True
            if self.lose_creation:
                raise OSError("lost")
            return self.album()
        if method == "PATCH":
            self.assertEqual(source, self.a)
            self.assertEqual(path, "/albums/" + self.target)
            self.assertEqual(self.members, {self.new})
            self.assertEqual(self.roles[self.viewer], "viewer")
            self.assertEqual(data, {"albumThumbnailAssetId": self.new})
            self.cover = self.new
            return self.album()
        self.assertEqual(method, "PUT")
        root = "/albums/" + self.target
        if path == root + "/assets":
            self.assertEqual(source, self.b)
            self.assertEqual(self.roles[self.viewer], "editor")
            self.assertEqual(data, {"ids": [self.new]})
            if self.fail_add:
                raise OSError("interrupted")
            if not self.ignore_add:
                self.members.add(self.new)
            return [dict(id=self.new, success=True)]
        self.assertEqual(source, self.a)
        if path == root + "/users":
            role = self.plan[self.source].album.roles[self.b]
            self.assertEqual(data["albumUsers"], [dict(userId=self.viewer, role=role)])
            self.roles[self.viewer] = role
        else:
            self.assertEqual(path, root + "/user/" + self.viewer)
            if data["role"] == "viewer" and self.fail_demote:
                raise OSError("interrupted")
            self.roles[self.viewer] = data["role"]

    def apply(self, allow=True, adopt=None, retry=None, confirm=None):
        with redirect_stdout(io.StringIO()):
            apply_shared(
                self.users, self.plan, self.state, allow, adopt, retry, confirm_viewer=confirm
            )

    def test_disk_full_saving_and_clearing_temporary_editor_access(self):
        with full_at("INSERT ON restore_ids WHEN NEW.kind='temporary-owner'", shared=True):
            with self.assertRaisesRegex(ValueError, "database or disk is full"):
                self.apply()
        self.assertEqual(self.roles[self.viewer], "viewer")
        self.assertFalse(self.pending_grants())
        self.assertFalse(self.members)
        self.assertFalse(any(body.get("role") == "editor" for _, _, _, body in self.writes))
        with full_at("DELETE ON restore_ids WHEN OLD.kind='temporary-owner'", shared=True):
            with self.assertRaisesRegex(ValidationError, "temporary editor"):
                self.apply()
        self.assertEqual(self.members, {self.new})
        self.assertEqual(self.roles[self.viewer], "viewer")
        self.assertEqual(self.pending_grants(), [(self.target, self.viewer)])
        with closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT source FROM restore_ids WHERE kind='temporary-owner'"
                ).fetchall(),
                [(self.target,)],
            )
        self.writes.clear()
        self.apply(confirm=[self.target, self.viewer])
        self.assertFalse(self.pending_grants())
        self.apply(False)
        self.assertFalse(self.writes)

    def test_shared_progress_counts_an_original_in_two_albums_once(self):
        self.plan[uid()] = self.plan[self.source]
        with (
            patch("immich_ctl.restore_progress.monotonic", side_effect=[0, 10]),
            redirect_stderr(io.StringIO()) as err,
        ):
            verify_assets(self.users, self.clients, self.plan, quiet=False)
        self.clients[self.b].read.assert_called_once_with("/assets/" + self.new)
        self.assertEqual(
            err.getvalue(), "Verifying shared originals: 1 / 1 (100.0%)  elapsed 0:00:10\n"
        )

    def test_contributor_cover_set_after_membership_and_cleanup(self):
        self.plan[self.source].album.cover = self.old
        self.apply()
        self.assertEqual(self.cover, self.new)
        with closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT source,destination FROM restore_ids WHERE kind='cover'"
                ).fetchall(),
                [(self.source, self.target)],
            )
        self.assertEqual(self.writes[-1][1], "PATCH")
        self.writes.clear()
        self.apply(False)
        self.cover = None
        with self.assertRaisesRegex(ValidationError, "Previously verified cover changed"):
            self.apply(False)
        self.assertFalse(self.writes)

    def test_individual_cover_drift_blocks_first_invitation(self):
        self.created = True
        owner = self.users[self.a]
        owner.albums[self.source] = self.target
        owner.verified_covers.add(self.source)
        owner.inventory[self.old] = self.users[self.b].inventory[self.old]
        self.asset["ownerId"] = owner.destination
        item = self.plan[self.source]
        item.existing = self.target
        item.album.cover = self.old
        item.contributions = {self.a: [(self.old, self.new)]}
        self.members.add(self.new)
        self.cover = uid()
        with patch.object(
            self.clients[self.a],
            "read",
            side_effect=lambda path: (
                self.asset if path == "/assets/" + self.new else self.read(self.a, path)
            ),
        ):
            with self.assertRaisesRegex(ValidationError, "Previously verified cover changed"):
                self.apply(False)
            self.assertFalse(self.writes)

            # A change after preflight must not be silently patched either.
            def edit_after_invite(method, path, data):
                self.write(self.a, method, path, data)
                self.cover = uid()

            self.cover = self.new
            with (
                patch.object(self.clients[self.a], "request", side_effect=edit_after_invite),
                self.assertRaisesRegex(ValidationError, "Previously verified cover changed"),
            ):
                self.apply(False)
            self.cover = self.new
            self.apply(False)
            self.assertEqual(
                [entry[2] for entry in self.writes], ["/albums/" + self.target + "/users"]
            )

    def test_late_shared_cover_drift_prevents_earlier_creation(self):
        self.plan[self.source].album.cover = self.old
        self.apply()
        self.cover = uid()
        self.writes.clear()
        other = PlannedAlbum(
            Album("Earlier", None, self.a, {self.a: "owner", self.b: "viewer"}, set()), None, {}
        )
        self.plan = {uid(): other, **self.plan}
        with self.assertRaisesRegex(ValidationError, "Previously verified cover changed"):
            self.apply(False)
        self.assertFalse(self.writes)

    def test_shared_cover_marker_must_match_album(self):
        self.plan[self.source].album.cover = self.old
        self.apply()
        self.writes.clear()
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("UPDATE restore_ids SET destination=? WHERE kind='cover'", (uid(),))
        with self.assertRaisesRegex(ValidationError, "Shared cover mapping differs"):
            self.apply(False)
        self.assertFalse(self.writes)

    def test_editor_contribution_and_metadata(self):
        album = self.plan[self.source].album
        album.roles[self.b] = "editor"
        album.description = "Family photos"
        self.apply(False)
        self.assertEqual(self.members, {self.new})
        self.assertEqual(self.roles[self.viewer], "editor")
        self.assertEqual(len(self.writes), 3)
        for call in self.client_factory.call_args_list:
            self.assertEqual(call.args[0], "https://example.org/api")
            self.assertEqual(call.args[2], 120)

    def test_server_claiming_success_cannot_hide_missing_members(self):
        self.ignore_add = True
        with self.assertRaisesRegex(ValidationError, "membership"):
            self.apply()
        self.assertEqual(self.roles[self.viewer], "viewer")
        self.ignore_add = False
        self.apply()
        self.assertEqual(self.members, {self.new})

    def test_membership_batches(self):
        client = Mock()
        ids = [uid() for _ in range(201)]
        client.request.side_effect = lambda method, path, data: [
            dict(id=x, success=True) for x in data["ids"]
        ]
        add_assets(client, self.target, ids)
        batches = [call.args[2]["ids"] for call in client.request.call_args_list]
        self.assertEqual([len(batch) for batch in batches], [100, 100, 1])
        self.assertEqual([x for batch in batches for x in batch], ids)

    def test_saved_album_mismatch_and_unknown_recovery_rows(self):
        self.apply()
        self.writes.clear()
        for kind, source, target in [
            ("verified", self.source, uid()),
            ("temporary", self.target, uid()),
            ("temporary", uid(), self.viewer),
            ("album", uid(), uid()),
            ("verified", uid(), uid()),
        ]:
            with self.subTest(kind=kind, source=source):
                with closing(sqlite3.connect(self.state)) as db, db:
                    db.execute(
                        "INSERT OR REPLACE INTO restore_ids VALUES (?,?,?)", (kind, source, target)
                    )
                message = {
                    "verified": "Verified album mapping changed"
                    if source == self.source
                    else "Unexpected shared album state",
                    "album": "Unexpected shared album state",
                    "temporary": "Invalid temporary editor recovery state",
                }
                with self.assertRaisesRegex(ValidationError, message[kind]):
                    self.apply()
                with closing(sqlite3.connect(self.state)) as db, db:
                    db.execute("DELETE FROM restore_ids WHERE kind=? AND source=?", (kind, source))
                    db.execute(
                        "INSERT OR REPLACE INTO restore_ids VALUES ('verified',?,?)",
                        (self.source, self.target),
                    )
        self.assertFalse(self.writes)

    def test_shared_journal_refuses_damaged_rows_even_outside_selection(self):
        self.apply()
        self.writes.clear()
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("UPDATE restore_ids SET destination=? WHERE kind='verified'", (uid(),))
        with self.assertRaisesRegex(ValidationError, "Verified album mapping changed"):
            apply_shared(self.users, self.plan, self.state, False, None, None, selection=set())
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("UPDATE restore_ids SET kind='unknown' WHERE kind='verified'")
        with self.assertRaisesRegex(ValidationError, "Unexpected shared album state"):
            self.apply()
        self.assertFalse(self.writes)

    def test_case_only_duplicate_outside_selected_albums_blocks_apply(self):
        self.apply()
        self.writes.clear()
        other = uid()
        self.plan[other] = self.plan[self.source]
        # A destination already claimed by the individual restore.
        existing = "abcdef01-0000-4000-8000-000000000000"
        self.users[self.a].albums[uid()] = existing
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("INSERT INTO restore_ids VALUES ('album', ?, ?)", (other, existing.upper()))
        with self.assertRaisesRegex(ValidationError, "Invalid shared album mapping"):
            apply_shared(
                self.users, self.plan, self.state, False, None, None, selection={self.source}
            )
        self.assertFalse(self.writes)

    def test_duplicate_title_does_not_allow_duplicate_destination_id(self):
        second = uid()
        self.plan[second] = self.plan[self.source]

        def reply(source, method, path, data):
            if path == "/albums" and self.created:
                return self.album()
            return self.write(source, method, path, data)

        self.clients[self.a].request.side_effect = lambda *args: reply(self.a, *args)
        with self.assertRaisesRegex(ValidationError, "Creation outcome unknown"):
            self.apply()
        with self.assertRaisesRegex(ValidationError, "Creation outcome unknown"):
            self.apply(retry=second)

    def test_existing_unrelated_album_and_unused_mapping(self):
        with patch.object(
            self.clients[self.a],
            "read",
            side_effect=lambda path: (
                [dict(id=uid(), albumName="Unrelated")]
                if path.startswith("/albums?")
                else self.read(self.a, path)
            ),
        ):
            self.apply()
        self.writes.clear()
        self.users[self.a].albums[uid()] = self.target
        with self.assertRaisesRegex(ValidationError, "already mapped"):
            self.apply()
        self.assertFalse(self.writes)

    def test_repeated_asset_does_not_skip_next_preflight(self):
        self.plan[self.source].contributions[self.b].extend([(self.old, self.new), (uid(), uid())])
        with patch.object(
            self.clients[self.b],
            "read",
            side_effect=[{"id": self.viewer}, self.asset, ValidationError("missing asset")],
        ) as read:
            with self.assertRaisesRegex(ValidationError, "missing asset"):
                self.apply()
            self.assertEqual(read.call_count, 3)
            self.assertNotEqual(read.call_args_list[1], read.call_args_list[2])
        self.assertFalse(self.writes)

    def test_individual_album_reused_without_promotion(self):
        self.created = True
        self.plan[self.source].existing = self.target
        self.plan[self.source].contributions = {}
        self.plan[self.source].album.members.clear()
        self.users[self.a].albums[self.source] = self.target
        self.apply(False)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes[0][2], f"/albums/{self.target}/users")
        self.apply(False)
        self.assertEqual(len(self.writes), 1)

    def test_unexpected_destination_is_not_shared(self):
        self.created = True
        self.plan[self.source].existing = self.target
        self.members.add(self.new)
        original = self.album()
        original.pop("hasSharedLink")
        for change in [
            {},
            dict(id=uid(), hasSharedLink=False),
            dict(albumName="Other", hasSharedLink=False),
            dict(description="Other", hasSharedLink=False),
            dict(hasSharedLink=True),
            dict(hasSharedLink=None),
            dict(hasSharedLink=0),
            dict(
                hasSharedLink=False,
                albumUsers=original["albumUsers"] + [dict(user=dict(id=uid()), role="editor")],
            ),
        ]:
            with (
                patch.object(self, "album", return_value={**original, **change}),
                self.assertRaises(ValidationError),
            ):
                self.apply()
        self.members.add(uid())
        with self.assertRaisesRegex(ValidationError, "membership"):
            self.apply()
        self.assertFalse(self.writes)

    def test_unrelated_destination_and_invalid_recovery_prevent_writes(self):
        with self.assertRaisesRegex(ValidationError, "no pending"):
            self.apply(retry=self.source)
        self.created = True
        with self.assertRaisesRegex(ValidationError, "Unmapped"):
            self.apply()
        self.created = False
        self.users[self.a].digest = uid()
        with self.assertRaisesRegex(ValueError, "different plan"):
            self.apply()
        self.assertFalse(self.writes)

    def test_lost_creation_rejects_nonempty_adoption(self):
        self.lose_creation = True
        with self.assertRaisesRegex(ValidationError, "unknown"):
            self.apply()
        self.members.add(self.new)
        with self.assertRaisesRegex(ValidationError, "empty private"):
            self.apply(adopt=self.target)
        self.assertEqual(len(self.writes), 1)

    def test_confirmed_failed_creation_can_retry(self):
        self.lose_creation = True
        with self.assertRaisesRegex(ValidationError, "unknown"):
            self.apply()
        self.created = False
        self.lose_creation = False
        self.apply(retry=self.source)
        self.assertEqual(self.members, {self.new})

    def test_no_permission_no_writes(self):
        with self.assertRaisesRegex(ValidationError, "allow-temporary-editor"):
            self.apply(False)
        self.assertFalse(self.writes)

    def test_wrong_credentials_and_server(self):
        self.users[self.b].config = self.users[self.a].config
        with self.assertRaisesRegex(ValidationError, "account mismatch"):
            self.apply()
        self.users[self.b].server = "other"
        with self.assertRaisesRegex(ValidationError, "server mismatch"):
            self.apply()
        self.assertFalse(self.writes)

    def test_reject_changed_original_before_writes(self):
        original = self.asset
        for change in [
            dict(id=uid()),
            dict(ownerId=uid()),
            dict(isTrashed=True),
            dict(visibility="hidden"),
            dict(libraryId=uid()),
            dict(checksum=base64.b64encode(b"x" * 20).decode()),
        ]:
            self.asset = {**original, **change}
            with self.assertRaises(ValidationError):
                self.apply()
        self.assertFalse(self.writes)

    def test_repeat_is_read_only_and_refuses_drift(self):
        self.apply()
        self.assertEqual(self.roles[self.viewer], "viewer")
        self.writes.clear()
        self.apply(False)
        self.members.clear()
        with self.assertRaisesRegex(ValidationError, "membership"):
            self.apply()
        self.members.add(self.new)
        self.roles[self.viewer] = "editor"
        with self.assertRaisesRegex(ValidationError, "roles"):
            self.apply()
        self.assertFalse(self.writes)

    def test_lost_creation_requires_adoption(self):
        self.lose_creation = True
        with self.assertRaisesRegex(ValidationError, "unknown"):
            self.apply()
        with self.assertRaisesRegex(ValidationError, "unknown"):
            self.apply()
        with self.assertRaisesRegex(ValidationError, "Unmapped"):
            self.apply(retry=self.source)
        self.apply(adopt=self.target)
        self.apply(False)
        self.assertEqual(self.members, {self.new})
        self.assertEqual(sum(method == "POST" for _, method, _, _ in self.writes), 1)

    def pending_grants(self):
        with closing(sqlite3.connect(self.state)) as db:
            return db.execute(
                "SELECT source,destination FROM restore_ids WHERE kind='temporary'"
            ).fetchall()

    def ambiguous_promotion(self):
        def timeout(method, path, body):
            if body.get("role") == "editor":
                raise TimeoutError("request may still be processing")
            return self.write(self.a, method, path, body)

        with patch.object(self.clients[self.a], "request", side_effect=timeout):
            with self.assertRaisesRegex(
                ValidationError, f"--confirm-viewer {self.target} {self.viewer}"
            ):
                self.apply()
        self.assertEqual(self.roles[self.viewer], "viewer")
        self.assertEqual(self.pending_grants(), [(self.target, self.viewer)])
        self.writes.clear()

    def test_http_denial_does_not_leave_ambiguous_grant(self):
        original = self.clients[self.a].request.side_effect

        def denied(method, path, body):
            if body.get("role") == "editor":
                client = AlbumClient("https://example.org/api", "dummy", 120)
                client.opener = Mock()
                client.opener.open.side_effect = HTTPError(
                    "https://example.org", 403, "denied", {}, None
                )
                return client.request(method, path, body)
            return original(method, path, body)

        with (
            patch.object(self.clients[self.a], "request", side_effect=denied),
            self.assertRaisesRegex(PermissionRejected, "HTTP 403"),
        ):
            self.apply()
        self.assertFalse(self.pending_grants())
        self.assertEqual(self.roles[self.viewer], "viewer")
        self.apply()
        self.assertEqual(self.members, {self.new})

    def pending_demotion(self):
        self.fail_demote = True
        with self.assertRaisesRegex(ValidationError, "temporary editor"):
            self.apply()
        self.fail_demote = False
        self.writes.clear()
        self.users[self.b].config.unlink()

    def test_owner_revokes_before_missing_viewer_credentials(self):
        self.pending_demotion()
        with self.assertRaises(ConfigError):
            self.apply()
        self.assertEqual(self.roles[self.viewer], "viewer")
        self.assertFalse(self.pending_grants())
        self.assertEqual(len(self.writes), 1)

    def test_ordinary_resume_repairs_before_missing_individual_state(self):
        self.pending_demotion()
        config = self.state.parent / "recovery.toml"
        config.write_text(
            '[accounts.A]\ndestination="A.ini"\nsnapshot="lost.json"\nstate="lost.db"\n[accounts.B]\n'
        )
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(
                main(["--apply", "--state", str(self.state), "--config", str(config)]), 1
            )
        self.assertEqual(self.roles[self.viewer], "viewer")
        self.assertFalse(self.pending_grants())

    def test_recovery_only_verifies_owner_and_needs_no_other_inputs(self):
        self.pending_demotion()
        args = ["--apply", "--state", str(self.state), "--recover-viewer"]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            wrong = self.state.parent / "wrong.ini"
            for host, key in [("example.org", "B"), ("elsewhere.example", "A")]:
                wrong.write_text(f"[immich]\nserver=https://{host}\napi_key={key}\n")
                self.assertEqual(main(args + [str(wrong)]), 1)
                self.assertTrue(self.pending_grants())
                self.assertFalse(self.writes)
            self.assertEqual(main(args + [str(self.users[self.a].config)]), 0)
        self.assertFalse(self.pending_grants())
        self.assertEqual(self.roles[self.viewer], "viewer")
        self.assertEqual(len(self.writes), 1)

    def test_recovery_only_retains_ambiguous_grant_until_confirmed(self):
        self.ambiguous_promotion()
        args = [
            "--apply",
            "--state",
            str(self.state),
            "--recover-viewer",
            str(self.users[self.a].config),
        ]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(args), 1)
            self.assertEqual(main(args + ["--confirm-viewer", self.target, uid()]), 1)
            self.assertTrue(self.pending_grants())
            self.assertEqual(main(args + ["--confirm-viewer", self.target, self.viewer]), 0)
        self.assertFalse(self.pending_grants())
        self.assertFalse(self.writes)

    def test_late_promotion_survives_repeated_viewer_reads(self):
        self.ambiguous_promotion()
        with self.assertRaisesRegex(ValidationError, "temporary editor"):
            self.apply()
        self.assertEqual(self.pending_grants(), [(self.target, self.viewer)])
        self.assertFalse(self.writes)
        # The server completes the original request after the failed resume.
        self.roles[self.viewer] = "editor"
        with self.assertRaisesRegex(ValidationError, "allow-temporary-editor"):
            self.apply(False)
        self.assertEqual(self.roles[self.viewer], "viewer")
        self.assertEqual(self.pending_grants(), [])
        self.assertEqual(len(self.writes), 1)

    def test_confirmation_is_specific_and_does_not_restart_sharing(self):
        self.ambiguous_promotion()
        for pair in [[uid(), self.viewer], [self.target, uid()]]:
            with self.assertRaisesRegex(ValidationError, "No matching"):
                self.apply(confirm=pair)
        self.roles[self.viewer] = "owner"
        with self.assertRaisesRegex(ValidationError, "temporary editor"):
            self.apply(confirm=[self.target, self.viewer])
        self.assertEqual(self.pending_grants(), [(self.target, self.viewer)])
        self.roles[self.viewer] = "viewer"
        self.apply(confirm=[self.target, self.viewer])
        self.assertFalse(self.writes)
        self.assertEqual(self.pending_grants(), [])
        self.apply()
        self.assertEqual(self.members, {self.new})

    def test_interrupted_contribution_restores_viewer(self):
        self.fail_add = True
        with self.assertRaises(OSError):
            self.apply()
        self.assertEqual(self.roles[self.viewer], "viewer")
        self.fail_add = False
        self.apply()
        self.assertEqual(self.roles[self.viewer], "viewer")

    def test_resume_first_repairs_incomplete_demotion(self):
        self.fail_demote = True
        with self.assertRaisesRegex(ValidationError, "temporary editor"):
            self.apply()
        self.assertEqual(self.roles[self.viewer], "editor")
        self.fail_demote = False
        self.writes.clear()
        self.apply(False)
        self.assertEqual(self.roles[self.viewer], "viewer")
        self.assertEqual(len(self.writes), 1)

    def test_bulk_results_require_exact_ids(self):
        client = Mock()
        for response in [
            None,
            [],
            [dict(id=uid(), success=True)],
            [dict(id=self.new, success=False, error="no_permission")],
        ]:
            client.request.return_value = response
            with self.assertRaises(ValidationError):
                add_assets(client, self.target, [self.new])
        client.request.return_value = [dict(id=self.new, success=False, error="duplicate")]
        add_assets(client, self.target, [self.new])
