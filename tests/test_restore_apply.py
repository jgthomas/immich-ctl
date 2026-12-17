import base64
import hashlib
import io
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from email import policy
from email.parser import BytesParser
from http.client import HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count as ticks
from itertools import islice
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from immich_ctl.restore import main
from immich_ctl.restore_apply import RestoreClient, Upload, completion_digest
from immich_ctl.restore_shared import read_account
from tests.restore_faults import full_at


class UploadStreamTest(unittest.TestCase):
    def test_upload_stream_ends_after_complete_multipart_body(self):
        content = b"a" * (1024 * 1024) + b"last bytes"
        client = RestoreClient("https://destination.example/api", "dummy", 120)
        destination = str(uuid4())

        def inspect(request, timeout):
            # Bound consumption so a broken EOF sentinel cannot hang this test.
            parts = list(islice(request.data, 10))
            self.assertLess(len(parts), 10)
            body = b"".join(parts)
            self.assertEqual(len(body), int(request.get_header("Content-length")))
            boundary = request.get_header("Content-type").split("boundary=")[1].encode()
            self.assertTrue(body.endswith(content + b"\r\n--" + boundary + b"--\r\n"))
            response = io.BytesIO(json.dumps({"id": destination}).encode())
            response.status = 201
            return response

        with tempfile.TemporaryDirectory() as folder, patch.object(client.opener, "open", inspect):
            path = Path(folder) / "video.mov"
            path.write_bytes(content)
            upload = Upload(path, hashlib.sha1(content).hexdigest(), {"filename": path.name})
            self.assertEqual(client.upload(upload, None), destination)


class RestoreApplyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = self.root / "archive"
        self.archive.mkdir()
        self.state = self.root / "resume.sqlite"
        self.config = self.root / "destination.ini"
        self.snapshot = self.root / "snapshot.json"
        self.owner = str(uuid4())
        self.source = str(uuid4())
        self.assets = {}
        self.albums = {}
        self.stacks = []
        self.lose_stack = False
        self.lose_cover = False
        self.patches = []
        self.posts = []
        self.read_failures = []
        self.upload_failure = None
        self.committed_failure = {}
        self.lose_upload = False
        self.lose_album = False
        self.truncate_upload = False
        self.truncate_album = False
        self.reject_album = False
        self.asset_detail_override = {}
        self.upload_fields = []
        test = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(1)

            def log_message(self, *args):
                pass

            def respond(self, body, status=200):
                if status == 201 and self.path in test.committed_failure:
                    status = test.committed_failure.pop(self.path)
                    body = {"message": "private gateway response"}
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def truncated_response(self, status=201):
                self.send_response(status)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"20\r\n{")
                self.close_connection = True

            def do_GET(self):
                path = self.path
                if path == "/api/stacks":
                    self.respond(test.stacks)
                elif path == "/api/users/me":
                    self.respond({"id": test.owner})
                elif path.startswith("/api/assets/"):
                    if test.read_failures:
                        failure = test.read_failures.pop(0)
                        if failure == "truncated":
                            self.truncated_response(200)
                        elif failure == "short":
                            body = json.dumps(test.assets[path.rsplit("/", 1)[-1]]).encode()
                            self.send_response(200)
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body[: len(body) // 2])
                            self.close_connection = True
                        else:
                            self.respond({}, failure)
                        return
                    self.respond(
                        {**test.assets[path.rsplit("/", 1)[-1]], **test.asset_detail_override}
                    )
                elif path.startswith("/api/albums/"):
                    self.respond(test.albums[path.rsplit("/", 1)[-1]])
                else:
                    self.respond({}, 404)

            def do_PATCH(self):
                album = test.albums[self.path.split("/")[-1]]
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                test.patches.append((self.path, body))
                album.update(body)
                if test.lose_cover:
                    test.lose_cover = False
                    self.close_connection = True
                    return
                self.respond(album)

            def do_POST(self):
                if self.headers.get("x-api-key") != "test-token":
                    self.respond({}, 401)
                    return
                if "Content-Length" not in self.headers:
                    self.respond({}, 411)
                    return
                try:
                    body = self.rfile.read(int(self.headers["Content-Length"]))
                except TimeoutError:
                    self.respond({}, 408)
                    return
                if self.path == "/api/search/metadata":
                    query = json.loads(body)["filter"]
                    albums = query.get("albumIds")
                    items = list(test.assets.values())
                    if albums:
                        (album,) = albums["any"]
                        items = [
                            test.assets[identity] for identity in test.albums[album]["assetIds"]
                        ]
                    self.respond({"assets": {"items": items, "nextCursor": None}})
                    return
                test.posts.append(self.path)
                identity = str(uuid4())
                if self.path == "/api/assets":
                    if test.upload_failure:
                        self.respond({"message": "private gateway response"}, test.upload_failure)
                        return
                    header = f"Content-Type: {self.headers['Content-Type']}\r\n\r\n"
                    message = BytesParser(policy=policy.default).parsebytes(header.encode() + body)
                    parts = {
                        part.get_param("name", header="content-disposition"): part.get_payload(
                            decode=True
                        )
                        for part in message.iter_parts()
                    }
                    if (
                        not {
                            "assetData",
                            "filename",
                            "fileCreatedAt",
                            "fileModifiedAt",
                            "visibility",
                        }
                        <= parts.keys()
                    ):
                        self.respond({}, 400)
                        return
                    test.upload_fields.append(parts)
                    checksum = base64.b64encode(hashlib.sha1(parts["assetData"]).digest()).decode()
                    motion = parts.get("livePhotoVideoId")
                    if motion:
                        motion_asset = test.assets[motion.decode()]
                        if motion_asset["visibility"] == "timeline":
                            motion_asset["visibility"] = "hidden"
                    test.assets[identity] = {
                        "id": identity,
                        "ownerId": test.owner,
                        "checksum": checksum,
                        "isTrashed": False,
                        "visibility": parts["visibility"].decode(),
                        "originalFileName": parts["filename"].decode(),
                        "isFavorite": parts.get("isFavorite", b"false") == b"true",
                        "livePhotoVideoId": motion.decode() if motion else None,
                    }
                    if test.lose_upload:
                        test.lose_upload = False
                        self.close_connection = True
                        return
                    if test.truncate_upload:
                        test.truncate_upload = False
                        self.truncated_response()
                        return
                    self.respond({"id": identity, "status": "created"}, 201)
                elif self.path == "/api/stacks":
                    ids = json.loads(body)["assetIds"]
                    stack = dict(
                        id=identity, primaryAssetId=ids[0], assets=[dict(id=i) for i in ids]
                    )
                    test.stacks.append(stack)
                    if test.lose_stack:
                        test.lose_stack = False
                        self.close_connection = True
                        return
                    self.respond(stack, 201)
                elif self.path == "/api/albums":
                    if test.reject_album:
                        test.reject_album = False
                        self.respond({}, 403)
                        return
                    test.albums[identity] = {
                        **json.loads(body),
                        "id": identity,
                        "ownerId": test.owner,
                    }
                    if test.lose_album:
                        test.lose_album = False
                        self.close_connection = True
                        return
                    if test.truncate_album:
                        test.truncate_album = False
                        self.truncated_response()
                        return
                    self.respond(test.albums[identity], 201)
                else:
                    self.respond({}, 404)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.config.write_text(f"[immich]\nserver = {self.url}\napi_key = test-token\n")
        self.data = {
            "schema_version": 1,
            "account_id": self.source,
            "checksum_algorithm": "sha1",
            "assets": [],
            "albums": [],
        }

    def add_asset(self, filename, motion=None, visibility="timeline", identity=None):
        identity = identity or str(uuid4())
        data = filename.encode()
        self.data["assets"].append(
            {
                "id": identity,
                "owner_id": self.source,
                "is_trashed": False,
                "checksum_kind": "content",
                "checksum": hashlib.sha1(data).hexdigest(),
                "live_photo_video_id": motion,
                "visibility": visibility,
            }
        )
        (self.archive / filename).write_bytes(data)
        (self.archive / (filename + ".json")).write_text(
            json.dumps(
                {
                    "id": identity,
                    "ownerId": self.source,
                    "originalFileName": filename,
                    "fileCreatedAt": "2020-01-01T00:00:00Z",
                    "fileModifiedAt": "2020-01-01T00:00:00Z",
                    "visibility": visibility,
                }
            )
        )
        return identity

    def add_album(self, name, members):
        identity = str(uuid4())
        self.data["albums"].append(
            {
                "id": identity,
                "name": name,
                "description": "test description",
                "asset_ids": members,
                "users": [{"user_id": self.source, "role": "owner"}],
            }
        )
        return identity

    def apply(self, *extra):
        self.snapshot.write_text(json.dumps(self.data))
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = main(
                [
                    "--archive",
                    str(self.archive),
                    "--snapshot",
                    str(self.snapshot),
                    "--apply",
                    "--config",
                    str(self.config),
                    "--state",
                    str(self.state),
                    *extra,
                ]
            )
        return code, out.getvalue(), err.getvalue()

    def test_progress_reports_verified_uploads_and_reuse_on_stderr(self):
        self.add_asset("private.jpg")
        self.add_asset("another.jpg")
        self.lose_upload = True
        with patch("immich_ctl.restore_progress.monotonic", side_effect=ticks(0, 10)):
            code, _, error = self.apply()
            self.assertEqual(code, 1)
            self.assertNotIn("Restoring originals:", error)
            code, output, progress = self.apply()
            self.assertEqual(code, 0, progress)
            self.assertIn("Indexing sidecars: 1 / 2 (50.0%)", progress)
            self.assertIn("Indexing sidecars: 2 / 2 (100.0%)", progress)
            self.assertIn("Checking archive originals: 2 / 2 (100.0%)", progress)
            self.assertIn("Scanning destination assets: 1 ", progress)
            self.assertIn("Restoring originals: 2 / 2 (100.0%) (1 uploaded, 1 reused)", progress)
            self.assertNotIn("private.jpg", progress)
            self.assertNotIn("elapsed", output)
            self.assertIn("Verified 2 destination originals (1 uploaded)", output)
            code, output, error = self.apply("--quiet")
            self.assertEqual((code, error), (0, ""))
            self.assertIn("Verified 2 destination originals (0 uploaded)", output)
            self.assets.clear()
            code, _, error = self.apply("--quiet")
            self.assertEqual(code, 1)
            self.assertIn("missing or has changed", error)

    def test_broken_archive_stops_before_any_destination_write(self):
        self.add_asset("photo.jpg")
        sidecar = self.archive / "photo.jpg.json"
        original = json.loads(sidecar.read_text())
        for bad in ('{"id":', json.dumps(dict(original, ownerId=str(uuid4())))):
            sidecar.write_text(bad)
            self.assertEqual(self.apply()[0], 1)
        sidecar.write_text(json.dumps(original))
        self.snapshot.write_text('{"assets":[')
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(
                main(
                    [
                        "--archive",
                        str(self.archive),
                        "--snapshot",
                        str(self.snapshot),
                        "--apply",
                        "--config",
                        str(self.config),
                        "--state",
                        str(self.state),
                    ]
                ),
                1,
            )
        self.assertIn("Cannot plan restore", err.getvalue())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.posts)

    def test_original_changed_or_removed_after_preview(self):
        self.add_asset("photo.jpg")
        path = self.archive / "photo.jpg"
        upload = RestoreClient.upload
        for remove in (False, True):

            def change(client, original, motion, remove=remove):
                if remove:
                    path.unlink()
                else:
                    path.write_bytes(b"changed")
                return upload(client, original, motion)

            path.write_bytes(b"photo.jpg")
            with patch.object(RestoreClient, "upload", change):
                code, _, error = self.apply()
            self.assertEqual(code, 1)
            self.assertIn("photo.jpg" if remove else "Original changed after preview", error)
            self.assertEqual(self.incomplete_assets(), {})
            self.assertFalse(self.posts)

    def test_bad_journals_are_never_initialised_or_replaced(self):
        self.add_asset("photo.jpg")
        for data in (b"", b"not a database", b"SQLite format 3\x00" + bytes(90)):
            self.state.write_bytes(data)
            self.assertEqual(self.apply()[0], 1)
            self.assertEqual(self.state.read_bytes(), data)
        self.state.unlink()
        with closing(sqlite3.connect(self.state)) as db:
            db.execute("CREATE TABLE unrelated (data TEXT)")
        self.assertIn("not an immich-restore state file", self.apply()[2])
        self.assertFalse(self.posts)

    def test_quick_check_rejects_a_readable_but_invalid_database(self):
        self.add_asset("photo.jpg")
        self.assertEqual(self.apply()[0], 0)
        self.posts.clear()
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("ALTER TABLE restore_ids ADD COLUMN valid INTEGER CHECK (valid=1)")
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute("UPDATE restore_ids SET valid=0")
        self.assertIn("failed SQLite integrity checks", self.apply()[2])
        self.assertFalse(self.posts)

    def test_missing_relationship_binding_cannot_hide_saved_cover_or_stack(self):
        a, b = self.add_asset("a.jpg"), self.add_asset("b.jpg")
        self.add_album("Example", [a, b])
        self.data["albums"][0]["cover_asset_id"] = a
        stack = str(uuid4())
        self.data["stacks"] = [dict(id=stack, primary_asset_id=a, asset_ids=[a, b])]
        self.assertEqual(self.apply()[0], 0)
        self.posts.clear()
        self.patches.clear()
        valid = self.state.read_bytes()
        for kind in ("cover", "stack"):
            self.state.write_bytes(valid)
            with closing(sqlite3.connect(self.state)) as db, db:
                db.execute("DELETE FROM restore_complete")
                db.execute("DELETE FROM restore_ids WHERE kind NOT IN ('album','asset',?)", (kind,))
            self.assertIn("Missing relationship plan", self.apply()[2])
        self.assertFalse(self.posts or self.patches)

    def test_missing_state_directory_or_unwritable_file_stops_upload(self):
        self.add_asset("photo.jpg")
        with patch("immich_ctl.restore_apply.os.open", side_effect=PermissionError("read only")):
            self.assertIn("read only", self.apply()[2])
        self.state = self.root / "missing" / "restore.sqlite"
        self.assertEqual(self.apply()[0], 1)
        self.assertFalse(self.posts)

    def test_completed_journal_damage_blocks_resume_without_changing_it(self):
        asset = self.add_asset("photo.jpg")
        self.add_album("Album", [asset])
        self.assertEqual(self.apply()[0], 0)
        self.posts.clear()
        valid = self.state.read_bytes()
        for sql in (
            "DELETE FROM restore_ids WHERE kind='album'",
            "DELETE FROM restore_ids WHERE kind='asset'",
            "DELETE FROM restore_ids WHERE kind='snapshot'",
            "DELETE FROM restore_identity",
            "DELETE FROM restore_complete",
            "UPDATE restore_complete SET digest='invalid'",
            "UPDATE restore_complete SET owner='other'",
            "UPDATE restore_complete SET server='other'",
            "INSERT INTO restore_complete SELECT * FROM restore_complete",
        ):
            with self.subTest(sql=sql):
                self.state.write_bytes(valid)
                with closing(sqlite3.connect(self.state)) as db, db:
                    db.execute(sql)
                damaged = self.state.read_bytes()
                code, _, error = self.apply()
                self.assertEqual(code, 1, error)
                self.assertIn("state", error)
                self.assertEqual(self.state.read_bytes(), damaged)
                self.assertFalse(self.posts)
        self.state.write_bytes(valid)
        self.assertEqual(self.apply()[0], 0)
        self.assertFalse(self.posts)

    def test_legacy_completion_digest_checked_before_upgrade(self):
        self.add_asset("photo.jpg")
        self.assertEqual(self.apply()[0], 0)
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("DELETE FROM restore_ids WHERE kind='snapshot'")
            server, owner = db.execute("SELECT server,owner FROM restore_complete").fetchone()
            digest = completion_digest(
                db, server, owner, hashlib.sha256(self.snapshot.read_bytes()).hexdigest()
            )
            db.execute("UPDATE restore_complete SET digest=?", (digest,))
        self.posts.clear()
        self.data["unused"] = "changed"
        self.assertIn("original snapshot", self.apply()[2])
        del self.data["unused"]
        self.assertEqual(self.apply()[0], 0)
        self.data["unused"] = "changed"
        self.assertEqual(self.apply()[0], 0)
        self.assertFalse(self.posts)

    def test_invalid_incomplete_mappings_block_writes(self):
        asset = self.add_asset("photo.jpg")
        album = self.add_album("Album", [asset])
        self.data["albums"][0]["cover_asset_id"] = asset
        self.upload_failure = 403
        self.assertEqual(self.apply()[0], 1)
        self.upload_failure = None
        self.posts.clear()
        for kind, source, target in [
            ("asset", asset, None),
            ("album", album, "broken"),
            ("album", str(uuid4()), None),
            ("stack", str(uuid4()), str(uuid4())),
            ("cover", album, str(uuid4())),
            ("bogus", asset, str(uuid4())),
        ]:
            with self.subTest(kind=kind, source=source):
                with closing(sqlite3.connect(self.state)) as db, db:
                    db.execute("DELETE FROM restore_ids WHERE kind != 'relationships'")
                    db.execute("INSERT INTO restore_ids VALUES (?, ?, ?)", (kind, source, target))
                code, _, error = self.apply()
                self.assertEqual(code, 1)
                if kind in ("stack", "bogus") or source not in (asset, album):
                    self.assertIn("Unexpected mapping in restore state", error)
                elif kind != "album":
                    self.assertIn(f"Invalid {kind} mapping in restore state", error)
                self.assertFalse(self.posts)

    def test_pending_album_does_not_mask_later_damage(self):
        first = self.add_album("One", [])
        second = self.add_album("Two", [])
        self.reject_album = True
        self.assertEqual(self.apply()[0], 1)
        self.posts.clear()
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("INSERT INTO restore_ids VALUES ('unknown',?,NULL)", (second,))
        self.assertIn("Unexpected mapping", self.apply("--retry-pending-album", first)[2])
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("UPDATE restore_ids SET kind='album' WHERE kind='unknown'")
        self.assertIn("Multiple pending albums", self.apply("--retry-pending-album", first)[2])
        self.assertFalse(self.posts)

    def test_full_disk_after_upload_stack_cover_and_completion(self):
        a, b = self.add_asset("a.jpg"), self.add_asset("b.jpg")
        self.add_album("Album", [a, b])
        self.data["albums"][0]["cover_asset_id"] = a
        self.data["stacks"] = [dict(id=str(uuid4()), primary_asset_id=b, asset_ids=[a, b])]
        for operation, count in [
            ("INSERT ON restore_ids WHEN NEW.kind='asset'", 0),
            ("INSERT ON restore_ids WHEN NEW.kind='stack'", 2),
            ("INSERT ON restore_ids WHEN NEW.kind='cover'", 2),
            ("INSERT ON restore_complete", 2),
        ]:
            with self.subTest(operation=operation), full_at(operation):
                code, _, error = self.apply()
                self.assertEqual(code, 1)
                self.assertIn("database or disk is full", error)
                self.assertEqual(len(self.incomplete_assets()), count)
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(self.posts, ["/api/assets", "/api/assets", "/api/stacks", "/api/albums"])
        self.assertEqual(len(self.patches), 1)

    def test_full_disk_before_and_after_album_creation(self):
        self.add_album("Album", [])
        with full_at("INSERT ON restore_ids WHEN NEW.kind='album' AND NEW.destination IS NULL"):
            self.assertIn("database or disk is full", self.apply()[2])
        self.assertFalse(self.posts)
        with full_at("INSERT ON restore_ids WHEN NEW.kind='album' AND NEW.destination IS NOT NULL"):
            self.assertIn("database or disk is full", self.apply()[2])
        self.assertEqual(self.incomplete_assets(), {})
        self.assertIn("Creation outcome unknown", self.apply()[2])
        (target,) = self.albums
        self.assertEqual(self.apply("--adopt-album", target)[0], 0)
        self.assertEqual(self.posts, ["/api/albums"])

    def test_recover_lost_stack_and_cover_responses(self):
        a, b = self.add_asset("a.jpg"), self.add_asset("b.jpg")
        old = str(uuid4())
        album = self.add_album("Stack", [a, b])
        self.data["albums"][0]["cover_asset_id"] = a
        self.data["stacks"] = [dict(id=old, primary_asset_id=b, asset_ids=[a, b])]
        self.lose_stack = self.lose_cover = True
        self.assertIn("outcome is unknown", self.apply()[2])
        self.assertFalse(self.albums)
        self.assertIn("outcome is unknown", self.apply()[2])
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(self.posts.count("/api/stacks"), 1)
        (target,) = self.albums
        ids = {a["originalFileName"]: a["id"] for a in self.assets.values()}
        self.assertEqual(
            self.patches, [("/api/albums/" + target, {"albumThumbnailAssetId": ids["a.jpg"]})]
        )
        self.assertEqual(self.stacks[0]["primaryAssetId"], ids["b.jpg"])
        with closing(sqlite3.connect(self.state)) as db:
            self.assertCountEqual(
                db.execute(
                    "SELECT kind, source, destination FROM restore_ids WHERE kind IN ('stack','cover')"
                ),
                [("stack", old, self.stacks[0]["id"]), ("cover", album, target)],
            )
        self.data["stacks"][0]["primary_asset_id"] = a
        self.assertIn("different cover or stack plan", self.apply()[2])
        self.data["stacks"][0]["primary_asset_id"] = b
        self.data["albums"][0]["cover_asset_id"] = b
        self.assertIn("different cover or stack plan", self.apply()[2])
        self.data["albums"][0]["cover_asset_id"] = a
        self.albums[target]["albumThumbnailAssetId"] = ids["b.jpg"]
        self.assertIn("Previously verified cover changed", self.apply()[2])
        self.assertEqual(len(self.patches), 1)
        self.stacks.clear()
        self.assertIn("Missing destination stack", self.apply()[2])
        self.assertEqual(self.posts.count("/api/stacks"), 1)

    def test_two_albums_can_share_a_cover_and_resume_in_different_order(self):
        a, b = self.add_asset("a.jpg"), self.add_asset("b.jpg")
        for name in ("One", "Two"):
            self.add_album(name, [a, b])
            self.data["albums"][-1]["cover_asset_id"] = a
        self.assertEqual(self.apply()[0], 0)
        self.data["albums"].reverse()
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(len(self.patches), 2)
        self.assertEqual(len({album["albumThumbnailAssetId"] for album in self.albums.values()}), 1)
        self.data["albums"][0]["cover_asset_id"] = b
        self.assertIn("Restore state belongs to a different cover or stack plan.", self.apply()[2])
        self.assertEqual(len(self.patches), 2)

    def test_stack_only_restore_binds_primary(self):
        a, b = self.add_asset("a.jpg"), self.add_asset("b.jpg")
        self.data["stacks"] = [dict(id=str(uuid4()), primary_asset_id=b, asset_ids=[a, b])]
        code, output, err = self.apply()
        self.assertEqual(code, 0, err)
        self.assertIn("Verified 1 destination stacks.", output)
        self.data["stacks"][0]["primary_asset_id"] = a
        self.assertIn("Restore state belongs to a different cover or stack plan.", self.apply()[2])

    def test_empty_relationships_bound_and_legacy_migrated_once(self):
        a, b = self.add_asset("a.jpg"), self.add_asset("b.jpg")
        self.add_album("Photos", [a, b])
        self.assertEqual(self.apply()[0], 0)
        self.posts.clear()
        self.data["stacks"] = [dict(id=str(uuid4()), primary_asset_id=a, asset_ids=[a, b])]
        self.assertIn("different cover or stack plan", self.apply()[2])
        del self.data["stacks"]
        self.data["albums"][0]["cover_asset_id"] = a
        self.assertIn("different cover or stack plan", self.apply()[2])
        self.assertFalse(self.posts or self.patches)
        # A pre-cover journal has no binding and may adopt the original snapshot once.
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("DELETE FROM restore_ids WHERE kind IN ('relationships', 'snapshot')")
            db.execute("DELETE FROM restore_complete")
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(len(self.patches), 1)
        self.data["albums"][0]["cover_asset_id"] = b
        self.assertIn("different cover or stack plan", self.apply()[2])
        self.assertEqual(len(self.patches), 1)

    def test_invalid_relationships_before_upload(self):
        a, b = self.add_asset("a.jpg"), self.add_asset("b.jpg")
        self.add_album("Bad", [a])
        self.data["albums"][0]["cover_asset_id"] = b
        self.assertIn("not an album member", self.apply()[2])
        self.data["albums"][0]["cover_asset_id"] = a
        self.data["stacks"] = [dict(id=str(uuid4()), primary_asset_id=a, asset_ids=[a, a, b])]
        self.assertIn("Invalid or overlapping stack", self.apply()[2])
        self.assertFalse(self.posts)
        self.assertFalse(self.state.exists())

    def test_full_restore_records_verified_destination_and_upgrades_old_state(self):
        self.data["server"] = "https://source.example/api"
        source = self.add_asset("photo.jpg")
        album = self.add_album("Example", [source])
        self.assertEqual(self.apply()[0], 0)
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("DELETE FROM restore_ids WHERE kind='snapshot'")
            db.execute("DROP TABLE restore_complete")
        with self.assertRaisesRegex(ValueError, "completed full restore"):
            read_account("A", self.snapshot, self.state)
        self.posts.clear()
        self.assertEqual(self.apply()[0], 0)
        self.assertFalse(self.posts)
        user = read_account("A", self.snapshot, self.state)
        self.assertEqual(user.destination, self.owner)
        self.assertEqual(user.assets, {source: next(iter(self.assets))})
        self.assertEqual(user.albums, {album: next(iter(self.albums))})
        self.assets.clear()
        self.assertEqual(self.apply()[0], 1)
        with self.assertRaisesRegex(ValueError, "completed full restore"):
            read_account("A", self.snapshot, self.state)

    def test_incomplete_legacy_journal_cannot_merge_identical_albums(self):
        first = self.add_album("Same", [])
        second = self.add_album("Same", [])
        self.lose_album = True
        self.assertEqual(self.apply()[0], 1)
        (target,) = self.albums
        self.posts.clear()
        with closing(sqlite3.connect(self.state)) as db, db:
            # Older journals had no uniqueness constraint on the destination.
            db.execute("DROP TABLE restore_ids")
            db.execute(
                "CREATE TABLE restore_ids (kind TEXT, source TEXT, destination TEXT, PRIMARY KEY(kind,source))"
            )
            db.executemany(
                "INSERT INTO restore_ids VALUES ('album', ?, ?)",
                [(first, target), (second, target)],
            )
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("Duplicate destination album", error)
        self.assertEqual(self.incomplete_assets(), {})
        self.assertFalse(self.posts or self.patches)

    def test_resume_accepts_v1_identity_regardless_of_album_order(self):
        first = self.add_album("First", [])
        second = self.add_album("Second", [])
        server = self.url + "/api"
        # Reproduce a pre-completion-record v1 checkpoint from its persisted format.
        document = [
            1,
            server,
            self.owner,
            self.source,
            {},
            {},
            {first: ["First", []], second: ["Second", []]},
            {first: "test description", second: "test description"},
        ]
        digest = hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("CREATE TABLE restore_identity (id TEXT NOT NULL)")
            db.execute("INSERT INTO restore_identity VALUES (?)", (digest,))
            db.execute(
                "CREATE TABLE restore_ids (kind TEXT, source TEXT, destination TEXT, PRIMARY KEY(kind,source))"
            )
        self.assertEqual(self.apply()[0], 0)
        self.data["albums"].reverse()
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(len(self.albums), 2)

    def test_apply_sets_a_bounded_client_timeout(self):
        with patch("immich_ctl.restore_apply.RestoreClient", wraps=RestoreClient) as client:
            self.assertEqual(self.apply()[0], 0)
        self.assertGreater(client.call_args.args[2], 0)
        self.assertLessEqual(client.call_args.args[2], 120)

    def test_restore_state_binds_known_favourites_and_upload_timestamps(self):
        self.add_asset("still.jpg")
        row = self.data["assets"][0]
        row["is_favorite"] = True
        self.assertEqual(self.apply()[0], 0)
        for key, value in [("is_favorite", False), ("file_created_at", "2022-03-04T05:06:07Z")]:
            with self.subTest(key=key):
                row[key] = value
                code, _, error = self.apply()
                self.assertEqual(code, 1)
                self.assertIn("different plan or destination", error)
                row["is_favorite"] = True

    def test_subset_does_not_mark_restore_complete(self):
        self.data["server"] = "https://source.example/api"
        selection = self.root / "one.txt"
        selection.write_text(self.add_asset("only.jpg"))
        self.assertEqual(self.apply("--asset-ids-file", str(selection))[0], 0)
        with self.assertRaisesRegex(ValueError, "completed full restore"):
            read_account("A", self.snapshot, self.state)

    def test_restore_resumes_lost_upload_and_reuses_ids_with_duplicate_album_names(self):
        motion = self.add_asset(
            "motion.mov", visibility="hidden", identity="ffffffff-0000-4000-8000-000000000000"
        )
        still = self.add_asset(
            "still.jpg", motion=motion, identity="00000000-0000-4000-8000-000000000000"
        )
        self.add_album("Same name", [still])
        self.add_album("Same name", [])
        self.lose_upload = True
        self.assertEqual(self.apply()[0], 1)
        self.assertEqual(len(self.assets), 1)
        self.assertFalse(self.albums)

        code, _, error = self.apply()
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(len(self.assets), 2)
        hidden = next(asset for asset in self.assets.values() if asset["visibility"] == "hidden")
        photo = next(asset for asset in self.assets.values() if asset["visibility"] == "timeline")
        self.assertEqual(photo["livePhotoVideoId"], hidden["id"])
        self.assertEqual(
            sorted(album["assetIds"] for album in self.albums.values()), [[], [photo["id"]]]
        )
        self.assertEqual(
            [fields["filename"] for fields in self.upload_fields], [b"motion.mov", b"still.jpg"]
        )
        self.assertEqual(self.upload_fields[1]["fileCreatedAt"], b"2020-01-01T00:00:00+00:00")
        self.assertEqual(self.upload_fields[1]["fileModifiedAt"], b"2020-01-01T00:00:00+00:00")
        self.assertTrue(
            all(album["description"] == "test description" for album in self.albums.values())
        )
        self.assertEqual(self.posts.count("/api/assets"), 2)
        self.assertEqual(self.posts.count("/api/albums"), 2)
        self.posts.clear()
        self.assertEqual(self.apply()[0], 0)
        self.assertFalse(self.posts)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)

        self.owner = str(uuid4())
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("different plan or destination", error)
        self.assertFalse(self.posts)

    def test_lost_album_response_requires_verified_adoption(self):
        source = self.add_asset("still.jpg")
        self.add_album("Test", [source])
        self.lose_album = True
        self.assertEqual(self.apply()[0], 1)
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("Creation outcome unknown", error)
        (album,) = self.albums.values()
        members = album["assetIds"]
        album["assetIds"] = []
        code, _, error = self.apply("--adopt-album", album["id"])
        self.assertEqual(code, 1)
        self.assertIn("differs from the plan", error)
        album["assetIds"] = members
        self.assertEqual(self.apply("--adopt-album", album["id"])[0], 0)
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(self.posts, ["/api/assets", "/api/albums"])

    def test_explicit_retry_for_rejected_album_creation(self):
        source = self.add_album("Empty", [])
        self.reject_album = True
        self.assertEqual(self.apply()[0], 1)
        self.assertFalse(self.albums)
        self.assertEqual(self.apply()[0], 1)
        self.assertEqual(self.apply("--retry-pending-album", source)[0], 0)
        self.assertEqual(len(self.albums), 1)

    def test_corrupt_original_prevents_writes_or_state_creation(self):
        self.add_asset("still.jpg")
        (self.archive / "still.jpg").write_bytes(b"damaged")
        self.assertEqual(self.apply()[0], 1)
        self.assertFalse(self.posts)
        self.assertFalse(self.state.exists())

    def test_resume_refuses_missing_or_replaced_saved_asset(self):
        source = self.add_asset("still.jpg")
        self.assertEqual(self.apply()[0], 0)
        ((destination, asset),) = self.assets.items()
        self.posts.clear()
        for replacement in (None, str(uuid4())):
            with self.subTest(replacement=replacement):
                self.assets.clear()
                if replacement:
                    self.assets[replacement] = {**asset, "id": replacement}
                code, _, error = self.apply()
                self.assertEqual(code, 1)
                self.assertIn(
                    f"Saved destination asset for {source} is missing or has changed", error
                )
                self.assertFalse(self.posts)
        with closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT kind, source, destination FROM restore_ids WHERE kind != 'relationships'"
                ).fetchall(),
                [("asset", source, destination)],
            )

    def test_resume_refuses_changed_asset_metadata(self):
        self.add_asset("still.jpg")
        self.assertEqual(self.apply()[0], 0)
        (asset,) = self.assets.values()
        original = asset.copy()
        foreign_id = str(uuid4())
        self.assets = {
            foreign_id: {**original, "id": foreign_id, "ownerId": str(uuid4())},
            **self.assets,
        }
        self.posts.clear()
        self.assertEqual(self.apply()[0], 0)
        for changes in (
            {"visibility": "archive"},
            {"livePhotoVideoId": str(uuid4())},
            {"isTrashed": True},
            {"ownerId": str(uuid4())},
        ):
            with self.subTest(changes=changes):
                asset.update(original | changes)
                code, _, error = self.apply()
                self.assertEqual(code, 1)
                self.assertIn("destination", error.lower())
                self.assertFalse(self.posts)

    def test_upload_discards_unverified_destination_responses(self):
        self.add_asset("still.jpg")
        self.add_album("Must stay uncreated", [])
        for changes in (
            {"id": str(uuid4())},
            {"ownerId": str(uuid4())},
            {"checksum": "different"},
            {"visibility": "archive"},
            {"isTrashed": True},
        ):
            with self.subTest(changes=changes):
                self.assets.clear()
                self.asset_detail_override = changes
                code, _, error = self.apply()
                self.assertEqual(code, 1)
                self.assertIn("destination", error.lower())
                self.assertFalse(self.albums)
                with closing(sqlite3.connect(self.state)) as db:
                    self.assertEqual(
                        db.execute(
                            "SELECT COUNT(*) FROM restore_ids WHERE kind != 'relationships'"
                        ).fetchone(),
                        (0,),
                    )

    def test_ambiguous_existing_matches_are_not_adopted(self):
        self.add_asset("still.jpg")
        self.lose_upload = True
        self.assertEqual(self.apply()[0], 1)
        (existing,) = self.assets.values()
        other = str(uuid4())
        self.assets[other] = {**existing, "id": other}
        self.posts.clear()
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("Ambiguous or trashed", error)
        self.assertFalse(self.posts)

    def test_state_file_cannot_be_an_input_or_inside_archive(self):
        self.add_asset("still.jpg")
        for target in (self.archive / "state.sqlite", self.snapshot, self.config):
            with self.subTest(target=target):
                code, _, error = self.apply("--state", str(target))
                self.assertEqual(code, 1)
                self.assertIn("outside the archive and separate from input files", error)
                self.assertFalse(self.posts)
        self.assertFalse((self.archive / "state.sqlite").exists())

    def test_same_account_and_changed_plan_are_refused(self):
        self.add_asset("still.jpg")
        destination = self.owner
        self.owner = self.source
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("destination account is the source account", error)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.posts)
        self.owner = destination
        self.assertEqual(self.apply()[0], 0)
        self.posts.clear()
        self.add_album("Changed plan", [])
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("different plan or destination", error)
        self.assertFalse(self.posts)

    def test_resume_detects_album_description_drift(self):
        self.add_album("Empty", [])
        self.assertEqual(self.apply()[0], 0)
        (album,) = self.albums.values()
        album["description"] = "changed by another user"
        self.posts.clear()
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("differs from the plan", error)
        album["description"] = "test description"
        album["id"] = str(uuid4())
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("differs from the plan", error)
        self.assertFalse(self.posts)

    def test_album_recovery_requires_pending_creation(self):
        self.add_asset("still.jpg")
        source = self.add_album("Empty", [])
        for flag, identity in (("--adopt-album", str(uuid4())), ("--retry-pending-album", source)):
            with self.subTest(flag=flag):
                code, _, error = self.apply(flag, identity)
                self.assertEqual(code, 1)
                self.assertIn("no pending album creation", error)
                self.assertFalse(self.posts)

    def test_invalid_upload_metadata_stops_before_writes(self):
        self.add_asset("still.jpg")
        path = self.archive / "still.jpg.json"
        metadata = json.loads(path.read_bytes())
        for fields, message in (
            ({"originalFileName": ""}, "Invalid original filename"),
            ({"originalFileName": "line\nbreak.jpg"}, "Invalid original filename"),
            ({"fileModifiedAt": "2020-01-01"}, "Invalid fileModifiedAt"),
        ):
            with self.subTest(fields=fields):
                path.write_text(json.dumps(metadata | fields))
                code, _, error = self.apply()
                self.assertEqual(code, 1)
                self.assertIn(message, error)
                self.assertFalse(self.posts)
                self.assertFalse(self.state.exists())

    def test_snapshot_visibility_and_filename_override_stale_sidecar(self):
        self.add_asset("old-name.jpg")
        self.data["assets"][0].update(visibility="archive", original_filename="new-name.jpg")
        self.assertEqual(self.apply()[0], 0)
        (asset,) = self.assets.values()
        self.assertEqual(asset["visibility"], "archive")
        self.assertEqual(asset["originalFileName"], "new-name.jpg")
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(self.posts, ["/api/assets"])

    def test_refuses_checksum_match_with_different_destination_filename(self):
        self.add_asset("still.jpg")
        self.lose_upload = True
        self.assertEqual(self.apply()[0], 1)
        (asset,) = self.assets.values()
        asset["originalFileName"] = "different.jpg"
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("filename", error)
        self.assertEqual(self.posts, ["/api/assets"])
        with closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM restore_ids WHERE kind != 'relationships'"
                ).fetchone(),
                (0,),
            )

    def incomplete_assets(self):
        with closing(sqlite3.connect(self.state.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("SELECT * FROM restore_complete").fetchall(), [])
            return dict(
                db.execute("SELECT source, destination FROM restore_ids WHERE kind='asset'")
            )

    @patch("immich_ctl.folder_validate.time.sleep")
    def test_truncated_verification_read_retries_without_repeating_upload(self, sleep):
        self.add_asset("retry.jpg")
        self.read_failures = ["truncated", 503]
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual([c.args for c in sleep.call_args_list], [(1,), (2,)])
        self.assertFalse(self.read_failures)
        self.assertEqual(self.posts, ["/api/assets"])

    @patch("immich_ctl.folder_validate.time.sleep")
    def test_short_content_length_retries_only_verification(self, sleep):
        self.add_asset("short.jpg")
        self.read_failures = ["short"]
        code, _, error = self.apply()
        self.assertEqual(code, 0, error)
        sleep.assert_called_once_with(1)
        self.assertEqual(self.posts, ["/api/assets"])

    @patch("immich_ctl.folder_validate.time.sleep")
    def test_verification_retry_exhaustion_recovers_without_duplicate(self, sleep):
        self.add_asset("retry.jpg")
        self.read_failures = [429, 500, "truncated"]
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("Connection failed", error)
        self.assertEqual(sleep.call_count, 2)
        self.assertFalse(self.read_failures)
        self.assertEqual(self.incomplete_assets(), {})
        self.assertEqual(len(self.assets), 1)
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(self.posts, ["/api/assets"])

    @patch("immich_ctl.folder_validate.time.sleep")
    def test_upload_errors_stop_after_one_attempt(self, sleep):
        self.add_asset("pending.jpg")
        for status in (401, 403, 429, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.posts.clear()
                self.upload_failure = status
                code, _, error = self.apply()
                self.assertEqual(code, 1)
                self.assertIn(f"HTTP {status}", error)
                if status in (401, 403):
                    self.assertIn("credentials and permissions", error)
                elif status == 429:
                    self.assertIn("rate limited", error)
                else:
                    self.assertIn("Outcome unknown. Resume", error)
                self.assertNotIn("private gateway response", error)
                self.assertNotIn("test-token", error)
                self.assertEqual(self.posts, ["/api/assets"])
                self.assertEqual(self.incomplete_assets(), {})
                self.assertFalse(self.assets)
                sleep.assert_not_called()
        self.upload_failure = None
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(len(self.assets), 1)

    def test_gateway_errors_after_committed_upload_and_album(self):
        source = self.add_asset("delayed.jpg")
        album = self.add_album("Delayed", [source])
        self.committed_failure = {"/api/assets": 502, "/api/albums": 504}
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("HTTP 502", error)
        self.assertNotIn("private gateway response", error)
        self.assertEqual(self.incomplete_assets(), {})
        self.assertEqual(self.posts, ["/api/assets"])
        (destination,) = self.assets
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("HTTP 504", error)
        self.assertNotIn("private gateway response", error)
        self.assertEqual(self.incomplete_assets(), {source: destination})
        (target,) = self.albums
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn(f"Creation outcome unknown for source album {album}", error)
        self.assertEqual(self.apply("--adopt-album", target)[0], 0)
        self.assertEqual(self.posts, ["/api/assets", "/api/albums"])

    def test_timeout_after_second_upload_retains_first_mapping(self):
        first, second = sorted([str(uuid4()), str(uuid4())])
        self.add_asset("first.jpg", identity=first)
        self.add_asset("second.jpg", identity=second)
        read = HTTPResponse.read

        def timeout(response, *args, **kwargs):
            if response.status == 201 and len(self.assets) == 2:
                raise TimeoutError("private timeout detail")
            return read(response, *args, **kwargs)

        with patch.object(HTTPResponse, "read", timeout):
            code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("Upload outcome unknown", error)
        self.assertNotIn("private timeout detail", error)
        first_id, _ = self.assets
        self.assertEqual(self.incomplete_assets(), {first: first_id})
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(self.posts, ["/api/assets", "/api/assets"])

    def test_truncated_write_responses_keep_progress_recoverable(self):
        source = self.add_asset("still.jpg")
        album_id = self.add_album("Test", [source])
        self.truncate_upload = True
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("Upload outcome unknown", error)
        self.assertEqual(self.posts, ["/api/assets"])

        self.truncate_album = True
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("operation outcome is unknown", error)
        self.assertEqual(self.posts, ["/api/assets", "/api/albums"])

        (album,) = self.albums.values()
        code, _, error = self.apply("--retry-pending-album", str(uuid4()))
        self.assertEqual(code, 1)
        self.assertIn(f"Creation outcome unknown for source album {album_id}", error)
        self.assertEqual(self.posts, ["/api/assets", "/api/albums"])
        self.assertEqual(self.apply("--adopt-album", album["id"])[0], 0)
        self.assertEqual(self.posts, ["/api/assets", "/api/albums"])

    def test_known_favourites_are_restored_and_verified_on_resume(self):
        self.add_asset("starred.jpg")
        self.data["assets"][0]["is_favorite"] = True
        self.add_asset("unstarred.jpg")
        self.data["assets"][1]["is_favorite"] = False
        self.add_asset("unknown.jpg")
        self.data["assets"][2]["is_favorite"] = None
        self.assertEqual(self.apply()[0], 0)
        fields = {part["filename"]: part.get("isFavorite") for part in self.upload_fields}
        self.assertEqual(
            fields, {b"starred.jpg": b"true", b"unstarred.jpg": b"false", b"unknown.jpg": None}
        )
        assets = {a["originalFileName"]: a for a in self.assets.values()}
        assets["unknown.jpg"]["isFavorite"] = True
        self.posts.clear()
        self.assertEqual(self.apply()[0], 0)
        assets["starred.jpg"]["isFavorite"] = False
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("Destination favourite state mismatch", error)
        self.assertFalse(self.posts)

    def test_existing_checkpoint_can_resume_with_known_favourite_metadata(self):
        self.add_asset("still.jpg")
        self.assertEqual(self.apply()[0], 0)
        (destination,) = self.assets
        self.data["assets"][0]["is_favorite"] = False
        self.posts.clear()
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(list(self.assets), [destination])
        self.assertFalse(self.posts)

    def test_live_photo_does_not_hide_a_reusable_timeline_video(self):
        motion = self.add_asset("motion.mov")
        self.add_asset("still.jpg", motion=motion)
        destination = str(uuid4())
        self.assets[destination] = {
            "id": destination,
            "ownerId": self.owner,
            "checksum": base64.b64encode(hashlib.sha1(b"motion.mov").digest()).decode(),
            "isTrashed": False,
            "visibility": "timeline",
            "originalFileName": "motion.mov",
            "livePhotoVideoId": None,
        }
        code, _, error = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("Immich hides the motion asset", error)
        self.assertEqual(self.assets[destination]["visibility"], "timeline")
        self.assertFalse(self.posts)
        self.assertFalse(self.state.exists())

    def test_upload_uses_snapshot_capture_time_and_sidecar_modification_time(self):
        self.add_asset("corrected.jpg")
        self.data["assets"][0]["file_created_at"] = "2019-05-23T11:22:56+01:00"
        self.assertEqual(self.apply()[0], 0)
        (fields,) = self.upload_fields
        self.assertEqual(fields["fileCreatedAt"], b"2019-05-23T11:22:56+01:00")
        self.assertEqual(fields["fileModifiedAt"], b"2020-01-01T00:00:00+00:00")
