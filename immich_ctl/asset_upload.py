"""Stream a checked original to Immich and return its asset ID."""

import base64
import hashlib
import json
import os
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

from immich_ctl.album import AlbumClient, asset_id
from immich_ctl.folder_validate import RESPONSE_LIMIT, ValidationError


@dataclass(frozen=True)
class Upload:
    path: Path
    checksum: str
    fields: dict[str, str]

    @property
    def encoded_checksum(self) -> str:
        return base64.b64encode(bytes.fromhex(self.checksum)).decode()


class UploadOutcomeUnknown(ValidationError):
    """A write may have reached Immich without a usable acknowledgement."""


class AssetUploadClient(AlbumClient):
    def upload(self, original: Upload, motion: str | None) -> str:
        # Restore reconciles IDs separately and retains its existing request format.
        return self.upload_result(original, motion, checksum_header=False)[0]

    def upload_result(
        self, original: Upload, motion: str | None = None, *, checksum_header: bool = True
    ) -> tuple[str, str]:
        boundary = secrets.token_hex(24)
        fields = dict(original.fields)
        if motion is not None:
            fields["livePhotoVideoId"] = motion
        prefix = "".join(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
            for name, value in fields.items()
        ).encode()
        filename = original.path.name.replace("%", "%25")
        for char, escape in (('"', "%22"), ("\r", "%0D"), ("\n", "%0A"), ("\\", "%5C")):
            filename = filename.replace(char, escape)
        prefix += (
            f'--{boundary}\r\nContent-Disposition: form-data; name="assetData"; filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        suffix = f"\r\n--{boundary}--\r\n".encode()
        with original.path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha1").hexdigest() != original.checksum:
                raise ValidationError("Original changed after preview.")
            stream.seek(0)

            def body() -> Iterator[bytes]:
                yield prefix
                yield from iter(lambda: stream.read(1024 * 1024), b"")
                yield suffix

            request = Request(
                self.server + "/assets",
                data=body(),
                headers={
                    "x-api-key": self.key,
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "Content-Length": str(
                        len(prefix) + os.fstat(stream.fileno()).st_size + len(suffix)
                    ),
                },
            )
            if checksum_header:
                request.add_header("x-immich-checksum", original.encoded_checksum)
            try:
                with self.opener.open(request, timeout=self.timeout) as response:
                    if response.status not in (200, 201):
                        raise UploadOutcomeUnknown("Unexpected upload response status.")
                    expected = getattr(response, "length", None)
                    payload = response.read(RESPONSE_LIMIT + 1)
                    if isinstance(expected, int) and len(payload) < expected:
                        raise UploadOutcomeUnknown(
                            "Upload outcome unknown. Response truncated. Resume to check the destination."
                        )
            except HTTPError as error:
                error.close()
                if error.code in (401, 403):
                    raise ValidationError(
                        f"Upload denied (HTTP {error.code}). Check destination credentials and permissions."
                    ) from None
                if error.code == 429:
                    raise ValidationError(
                        "Upload rate limited (HTTP 429). Wait before resuming."
                    ) from None
                if 500 <= error.code < 600:
                    raise UploadOutcomeUnknown(
                        f"Upload returned HTTP {error.code}. Outcome unknown. Resume to check the destination."
                    ) from None
                raise ValidationError(f"Upload returned HTTP {error.code}.") from None
            except (OSError, HTTPException):
                raise UploadOutcomeUnknown(
                    "Upload outcome unknown. Resume to check the destination."
                ) from None
        if len(payload) > RESPONSE_LIMIT:
            raise UploadOutcomeUnknown(
                "Upload response too large. Resume to check the destination."
            )
        try:
            result = json.loads(payload)
            identity = asset_id(result["id"])
            status = result.get("status")
            if checksum_header and status not in ("created", "duplicate"):
                raise ValueError()
            return identity, status or "unknown"
        except (ValueError, KeyError, TypeError):
            raise UploadOutcomeUnknown(
                "Invalid upload response. Resume to check the destination."
            ) from None
