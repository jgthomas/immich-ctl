"""Exercise the real upload client against a disposable HTTP endpoint."""

import base64
import hashlib
import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from uuid import uuid4

from immich_ctl.upload import main


class UploadApiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.photo = self.root / "one.jpg"
        self.photo.write_bytes(b"photo")
        self.video = self.root / "two.mp4"
        self.video.write_bytes(b"video")
        self.owner = str(uuid4())
        self.identity = str(uuid4())
        self.digest = hashlib.sha1(b"photo").hexdigest()
        self.encoded = base64.b64encode(bytes.fromhex(self.digest)).decode()
        self.detail = dict(
            id=self.identity,
            ownerId=self.owner,
            checksum=self.encoded,
            libraryId=None,
            isTrashed=False,
        )
        self.duplicate = dict(
            id=self.digest,
            action="reject",
            reason="duplicate",
            assetId=self.identity,
            isTrashed=False,
        )
        self.accept = dict(id=self.digest, action="accept")
        self.results = [self.accept]
        self.upload_status = 201
        self.response = dict(status="created", id=self.identity)
        self.truncated = False
        self.requests = []
        self.uploads = []
        self.checks = []
        test = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(1)

            def log_message(self, *args):
                pass

            def reply(self, data, status=200, truncated=False):
                payload = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload) + int(truncated)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                test.requests.append(self.path)
                if self.path == "/api/users/me":
                    self.reply({"id": test.owner})
                elif self.path == "/api/assets/" + test.identity:
                    self.reply(test.detail)
                else:
                    self.reply({}, 404)

            def do_POST(self):
                test.requests.append(self.path)
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/api/assets/bulk-upload-check":
                    test.checks.append(json.loads(body))
                    self.reply({"results": test.results})
                elif self.path == "/api/assets":
                    test.uploads.append((self.headers.get("x-immich-checksum"), body))
                    test.results = [test.duplicate]
                    if test.upload_status is None:
                        self.close_connection = True
                        return
                    self.reply(test.response, test.upload_status, test.truncated)
                else:
                    self.reply({}, 404)

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.config = self.root / "account.ini"
        self.config.write_text(
            f"[immich]\nserver=http://127.0.0.1:{server.server_port}\napi_key=dummy\n"
        )

    def invoke(self, *paths, expected=0):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            result = main(["--config", str(self.config), *map(str, paths)])
        self.assertEqual(result, expected, err.getvalue())
        return out.getvalue() + err.getvalue()

    def test_created_then_existing_skips_second_upload(self):
        self.assertIn(f'UPLOADED "{self.photo}" -> {self.identity}', self.invoke(self.photo))
        self.assertEqual(self.checks, [{"assets": [{"id": self.digest, "checksum": self.digest}]}])
        self.assertEqual(self.uploads[0][0], self.encoded)
        self.assertIn(b"\r\nphoto\r\n", self.uploads[0][1])
        self.assertIn(f'EXISTING "{self.photo}" -> {self.identity}', self.invoke(self.photo))
        self.assertEqual(len(self.uploads), 1)
        self.assertEqual(self.requests.count("/api/assets/" + self.identity), 2)

    def test_concurrent_duplicate(self):
        self.upload_status = 200
        self.response["status"] = "duplicate"
        self.assertIn(f'EXISTING "{self.photo}" -> {self.identity}', self.invoke(self.photo))
        self.assertEqual(self.requests[-1], "/api/assets/" + self.identity)

    def test_uncertain_outcome_never_resends(self):
        for status, truncated in [(500, False), (201, True), (None, False)]:
            with self.subTest(status=status):
                self.results = [self.accept]
                self.upload_status = status
                self.truncated = truncated
                before = len(self.uploads)
                self.assertIn("RECONCILED", self.invoke(self.photo))
                self.assertEqual(len(self.uploads), before + 1)
                self.assertEqual(
                    self.requests[-2:],
                    ["/api/assets/bulk-upload-check", "/api/assets/" + self.identity],
                )

    def test_unknown_without_match_fails(self):
        self.response = {}
        self.duplicate = self.accept
        self.assertIn("outcome unknown", self.invoke(self.photo, expected=1))
        self.assertEqual(len(self.uploads), 1)
        self.assertEqual(len(self.checks), 2)

    def test_explicit_denial_is_not_reconciled(self):
        self.upload_status = 403
        self.assertIn("403", self.invoke(self.photo, expected=1))
        self.assertEqual(len(self.checks), 1)
        self.assertEqual(len(self.uploads), 1)

    def test_failed_preflight_prevents_all_writes(self):
        video = dict(id=hashlib.sha1(b"video").hexdigest(), action="accept")
        for rows in [
            [video],
            [video, video],
            [video, dict(self.duplicate, isTrashed=True)],
            [video, dict(self.duplicate, isTrashed=None)],
            [video, dict(self.duplicate, reason="unsupported-format")],
            [video, dict(self.accept, assetId=self.identity)],
            [video, dict(self.accept, reason="unsupported-format")],
            [video, dict(self.accept, isTrashed=False)],
            [video, dict(self.duplicate, action="unknown")],
            [video, None],
        ]:
            with self.subTest(rows=rows):
                self.results = rows
                self.invoke(self.video, self.photo, expected=1)
        self.results = [self.duplicate, video]
        self.detail["ownerId"] = str(uuid4())
        output = self.invoke(self.video, self.photo, expected=1)
        self.assertIn(str(self.photo), output)
        self.assertIn("Cannot verify", output)
        self.assertFalse(self.uploads)

    def test_post_upload_verification_is_required(self):
        for field, value in [
            ("ownerId", str(uuid4())),
            ("checksum", "wrong"),
            ("id", str(uuid4())),
            ("isTrashed", True),
            ("isTrashed", None),
            ("libraryId", str(uuid4())),
        ]:
            with self.subTest(field=field):
                self.results = [self.accept]
                previous = self.detail[field]
                self.detail[field] = value
                output = self.invoke(self.photo, expected=1)
                self.assertIn("Cannot verify", output)
                self.assertNotIn("UPLOADED", output)
                self.detail[field] = previous

    def test_unverified_reconciliation_fails(self):
        self.upload_status = None
        self.detail["checksum"] = "wrong"
        output = self.invoke(self.photo, expected=1)
        self.assertIn("Cannot verify", output)
        self.assertNotIn("RECONCILED", output)
        self.assertEqual(len(self.uploads), 1)

    def test_all_batches_checked_before_upload(self):
        paths = [self.root / f"{i}.jpg" for i in range(101)]
        self.results = []
        for i, path in enumerate(paths):
            data = str(i).encode()
            path.write_bytes(data)
            if i < 100:
                self.results.append(dict(id=hashlib.sha1(data).hexdigest(), action="accept"))
        self.results.reverse()
        # The second response deliberately repeats the first batch.
        self.invoke(*paths, expected=1)
        self.assertEqual([len(check["assets"]) for check in self.checks], [100, 1])
        self.assertFalse(self.uploads)

    def test_failed_lookup_after_disconnect_keeps_outcome_unknown(self):
        self.upload_status = None
        self.duplicate = dict(self.duplicate, isTrashed=True)
        output = self.invoke(self.photo, expected=1)
        self.assertIn("outcome unknown", output)
        self.assertIn("trash", output)
        self.assertEqual(len(self.uploads), 1)
        self.assertEqual(len(self.checks), 2)

    def test_unknown_upload_status_requires_reconciliation(self):
        for status in (None, "pending"):
            with self.subTest(status=status):
                self.results = [self.accept]
                self.response = dict(id=self.identity, status=status)
                output = self.invoke(self.photo)
                self.assertIn("RECONCILED", output)
                self.assertNotIn("EXISTING", output)
                self.assertEqual(
                    self.requests[-2:],
                    ["/api/assets/bulk-upload-check", "/api/assets/" + self.identity],
                )

    def test_trashed_duplicate_identifies_file_without_uploading(self):
        self.results = [dict(self.duplicate, isTrashed=True)]
        output = self.invoke(self.photo, expected=1)
        self.assertIn(str(self.photo), output)
        self.assertIn("trash", output)
        self.assertFalse(self.uploads)
