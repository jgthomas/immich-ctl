import base64
import hashlib
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from immich_ctl.upload import main


class UploadTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        config = self.root / "account.ini"
        config.write_text("[immich]\nserver=https://example.invalid\napi_key=test-secret\n")
        self.args = ["--config", str(config)]
        self.photo = self.root / "summer trip.JPG"
        self.photo.write_bytes(b"photo")
        self.video = self.root / "clip.mp4"
        self.video.write_bytes(b"video")
        self.output = io.StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.enterContext(redirect_stderr(self.output))
        self.owner = str(uuid4())
        self.read = self.enterContext(
            patch("immich_ctl.upload.AssetUploadClient.read", side_effect=self.lookup)
        )
        self.send = self.enterContext(patch("immich_ctl.upload.AssetUploadClient.upload_result"))

    def lookup(self, path, body=None):
        if path == "/users/me":
            return {"id": self.owner}
        if path == "/assets/bulk-upload-check":
            return {"results": [{"action": "accept", "id": item["id"]} for item in body["assets"]]}
        content = {"/assets/first-id": b"photo", "/assets/second-id": b"video"}[path]
        return {
            "id": path.split("/")[-1],
            "ownerId": self.owner,
            "isTrashed": False,
            "checksum": base64.b64encode(hashlib.sha1(content).digest()).decode(),
        }

    def test_upload(self):
        self.send.side_effect = [("first-id", "created"), ("second-id", "created")]
        copy = self.root / "copy.jpg"
        copy.write_bytes(self.photo.read_bytes())
        self.assertEqual(
            main(self.args + list(map(str, [self.photo, self.video, copy, self.photo]))), 0
        )
        self.assertEqual(self.send.call_count, 2)
        first = self.send.call_args_list[0].args[0]
        self.assertEqual(first.fields["filename"], self.photo.name)
        self.assertEqual(first.fields["visibility"], "timeline")
        self.assertEqual(self.send.call_args_list[1].args[0].path, self.video)
        self.assertEqual(self.output.getvalue().count("first-id"), 2)
        self.assertIn("second-id", self.output.getvalue())
        self.assertIn("3 processed, 2 uploaded, 1 existing, 0 reconciled", self.output.getvalue())
        self.assertEqual(len(self.read.call_args_list[1].args[1]["assets"]), 2)

    def test_preflight(self):
        empty = self.root / "empty.jpg"
        empty.touch()
        link = self.root / "link.jpg"
        link.symlink_to(self.photo)
        for path in [empty, link, self.root, self.root / "missing.png", self.root / "account.ini"]:
            with self.subTest(path=path):
                self.assertEqual(main(self.args + [str(self.photo), str(path)]), 1)
        self.send.assert_not_called()

    def test_dry_run(self):
        self.assertEqual(main(self.args + ["--dry-run", str(self.video)]), 0)
        self.read.assert_not_called()
        self.assertIn("Would upload", self.output.getvalue())
        self.send.assert_not_called()

    def test_stop_on_error(self):
        self.send.side_effect = OSError("test-secret")
        self.assertEqual(main(self.args + [str(self.photo), str(self.video)]), 1)
        self.send.assert_called_once()
        self.assertNotIn("test-secret", self.output.getvalue())

    def test_non_utf8_filename_stops_whole_batch(self):
        invalid = self.root / "invalid-\udcff.jpg"
        invalid.write_bytes(b"other")
        self.send.return_value = "unexpected"
        for options in (["--dry-run"], []):
            with self.subTest(options=options):
                self.assertEqual(main(self.args + options + [str(self.photo), str(invalid)]), 1)
        self.send.assert_not_called()
        self.assertIn("UTF-8", self.output.getvalue())
        self.assertNotIn("Would upload", self.output.getvalue())

    def test_changed_duplicate_does_not_receive_first_asset_id(self):
        copy = self.root / "copy.jpg"
        copy.write_bytes(self.photo.read_bytes())

        def change_copy(original):
            copy.write_bytes(b"other")
            return "first-id", "created"

        self.send.side_effect = change_copy
        self.assertEqual(main(self.args + [str(self.photo), str(copy)]), 1)
        self.send.assert_called_once()
        self.assertEqual(self.output.getvalue().count("first-id"), 1)
        self.assertIn("copy.jpg", self.output.getvalue())
        self.assertIn("changed", self.output.getvalue())

    def test_account_timeout_and_utc_metadata(self):
        os.utime(self.photo, (1_700_000_000, 1_700_000_000))
        for options, timeout in [([], 120), (["--timeout", "0.5"], 0.5)]:
            with (
                self.subTest(timeout=timeout),
                patch("immich_ctl.upload.AssetUploadClient") as client,
            ):
                client.return_value.read.side_effect = self.lookup
                client.return_value.upload_result.return_value = ("first-id", "created")
                self.assertEqual(main(self.args + options + [str(self.photo)]), 0)
                client.assert_called_once_with(
                    "https://example.invalid/api", "test-secret", timeout
                )
                (original,) = client.return_value.upload_result.call_args.args
                for field in ("fileCreatedAt", "fileModifiedAt"):
                    self.assertEqual(original.fields[field], "2023-11-14T22:13:20+00:00")

    def test_reject_invalid_options_before_upload(self):
        invalid = [[], self.args + ["--dry"]]
        invalid.extend(self.args + ["--timeout", value] for value in ("0", "-1", "inf", "nan"))
        for options in invalid:
            with self.subTest(options=options), self.assertRaises(SystemExit) as error:
                main(options + [str(self.photo)])
            self.assertEqual(error.exception.code, 2)
        self.send.assert_not_called()

    def test_preview_lists_reuse_and_continues_to_next_file(self):
        copy = self.root / "X-copy.jpg"
        copy.write_bytes(self.photo.read_bytes())
        files = [str(self.photo), str(copy), str(self.video)]
        self.assertEqual(main(self.args + ["--dry-run", *files]), 0)
        self.assertEqual(
            self.output.getvalue().splitlines(),
            [
                f'Would upload "{self.photo}"',
                f'Would reuse "{self.photo}" for "{copy}"',
                f'Would upload "{self.video}"',
            ],
        )
        self.send.assert_not_called()

    def test_error_goes_to_stderr_and_redacts_secret(self):
        self.send.side_effect = OSError("failed test-secret")
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(self.args + [str(self.photo)]), 1)
        self.assertEqual(self.output.getvalue(), "")
        self.assertIn("failed [REDACTED]", err.getvalue())
        self.assertNotIn("test-secret", err.getvalue())

    def test_interruption_stops_batch(self):
        self.send.side_effect = KeyboardInterrupt
        self.assertEqual(main(self.args + [str(self.photo), str(self.video)]), 130)
        self.send.assert_called_once()

    def test_malformed_preflight_does_not_start_upload(self):
        for response in (None, {}, {"results": {}}, {"results": [None]}):
            with self.subTest(response=response):
                self.read.side_effect = [{"id": self.owner}, response]
                self.assertEqual(main(self.args + [str(self.photo)]), 1)
        self.send.assert_not_called()

    def test_missing_or_invalid_account_stops_before_checksum_lookup(self):
        for user in (None, {}, {"id": "invalid"}):
            with self.subTest(user=user):
                self.read.reset_mock()
                self.read.side_effect = [user]
                self.assertEqual(main(self.args + [str(self.photo)]), 1)
                self.read.assert_called_once_with("/users/me")
                self.assertIn(str(self.root / "account.ini"), self.output.getvalue())
        self.send.assert_not_called()
