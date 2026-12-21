import hashlib
import io
import json
import tempfile
import unittest
from itertools import islice
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from immich_ctl.asset_upload import AssetUploadClient, Upload
from immich_ctl.folder_validate import ValidationError


class UploadStreamTest(unittest.TestCase):
    def test_upload_stream_ends_after_complete_multipart_body(self):
        content = b"a" * (1024 * 1024) + b"last bytes"
        client = AssetUploadClient("https://destination.example/api", "dummy", 120)
        destination = str(uuid4())

        def inspect(request, timeout):
            # Bound consumption so a broken EOF sentinel cannot hang this test.
            parts = list(islice(request.data, 10))
            self.assertLess(len(parts), 10)
            self.assertEqual(timeout, 120)
            self.assertIsNone(request.get_header("X-immich-checksum"))
            self.assertTrue(all(len(chunk) <= 1024 * 1024 for chunk in parts[1:-1]))
            self.assertEqual(b"".join(parts[1:-1]), content)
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

    def test_escaped_filename_and_existing_asset_response(self):
        client = AssetUploadClient("https://destination.example/api", "dummy", 30)
        destination = str(uuid4())
        with tempfile.TemporaryDirectory() as folder, patch.object(client.opener, "open") as send:
            path = Path(folder) / '100%"\\\r\n.jpg'
            path.write_bytes(b"data")
            original = Upload(path, hashlib.sha1(b"data").hexdigest(), {"filename": "original.jpg"})
            response = send.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = json.dumps({"id": destination}).encode()
            self.assertEqual(client.upload(original, None), destination)
            request = send.call_args.args[0]
            header = next(iter(request.data))
            self.assertIn(b'filename="100%25%22%5C%0D%0A.jpg"\r\n', header)
            self.assertNotIn(b"boundary=None", request.get_header("Content-type").encode())

    def test_response_status_limit_and_invalid_payload(self):
        client = AssetUploadClient("https://destination.example/api", "dummy", 30)
        destination = str(uuid4())
        payload = json.dumps({"id": destination}).encode()
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(client.opener, "open") as send,
            patch("immich_ctl.asset_upload.RESPONSE_LIMIT", len(payload)),
        ):
            path = Path(folder) / "original.jpg"
            path.write_bytes(b"data")
            original = Upload(path, hashlib.sha1(b"data").hexdigest(), {"filename": path.name})
            response = send.return_value.__enter__.return_value
            response.status = 201
            response.read.return_value = payload
            self.assertEqual(client.upload(original, None), destination)
            response.read.assert_called_once_with(len(payload) + 1)
            for status, body, message in [
                (202, payload, "response status"),
                (201, payload + b" ", "too large"),
                (201, b"{}", "Invalid upload response"),
            ]:
                with self.subTest(status=status, body=body):
                    response.status = status
                    response.read.return_value = body
                    with self.assertRaisesRegex(ValidationError, message):
                        client.upload(original, None)
