"""Upload named photos and videos to the configured Immich account."""

import argparse
import hashlib
import json
import math
import sys
from datetime import UTC, datetime
from pathlib import Path

from immich_ctl.album import asset_id
from immich_ctl.asset_upload import AssetUploadClient, Upload, UploadOutcomeUnknown
from immich_ctl.config import ConfigError, load_config
from immich_ctl.folder_validate import ValidationError
from immich_ctl.takeout import media_type


def prepare(path: Path) -> Upload:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular file, not a directory or symbolic link.")
    if media_type(path.name) == "Other" or any(c in path.name for c in "\r\n"):
        raise ValueError("Expected a photo or video filename.")
    try:
        path.name.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Filename must be valid UTF-8.") from None
    info = path.stat()
    if not info.st_size:
        raise ValueError("Empty file.")
    modified = datetime.fromtimestamp(info.st_mtime, UTC).isoformat()
    with path.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha1").hexdigest()
    return Upload(
        path,
        checksum,
        {
            "filename": path.name,
            "fileCreatedAt": modified,
            "fileModifiedAt": modified,
            "visibility": "timeline",
        },
    )


def existing_assets(client: AssetUploadClient, originals: list[Upload]) -> dict[str, str]:
    """Match by the echoed client ID, regardless of response order."""
    existing = {}
    for start in range(0, len(originals), 100):
        batch = originals[start : start + 100]
        pending = {item.checksum: item.path for item in batch}
        body = {"assets": [{"id": item.checksum, "checksum": item.checksum} for item in batch]}
        response = client.read("/assets/bulk-upload-check", body)
        if not isinstance(response, dict) or not isinstance(response.get("results"), list):
            raise ValidationError("Invalid bulk upload check response.")
        for row in response["results"]:
            checksum = row.get("id") if isinstance(row, dict) else None
            if not isinstance(checksum, str) or checksum not in pending:
                raise ValidationError("Unexpected or repeated upload check ID.")
            path = pending.pop(checksum)
            if row.get("action") == "accept":
                if any(row.get(field) is not None for field in ("reason", "assetId", "isTrashed")):
                    raise ValidationError("Conflicting upload check result.")
                continue
            if row.get("action") != "reject" or row.get("reason") != "duplicate":
                raise ValidationError(f"Immich rejected {path} during preflight.")
            if row.get("isTrashed") is not False:
                raise ValidationError(
                    f"Duplicate of {path} is in trash or has unknown trash status."
                )
            existing[checksum] = asset_id(row.get("assetId"))
        if pending:
            raise ValidationError("Incomplete bulk upload check response.")
    return existing


def verify(client: AssetUploadClient, owner: str, original: Upload, identity: str) -> None:
    detail = client.read(f"/assets/{identity}")
    if (
        not isinstance(detail, dict)
        or detail.get("id") != identity
        or detail.get("ownerId") != owner
        or detail.get("checksum") != original.encoded_checksum
        or detail.get("isTrashed") is not False
        or detail.get("libraryId") is not None
    ):
        raise ValidationError(
            f"Cannot verify asset {identity} as active, owned and byte-identical."
        )


def send(client: AssetUploadClient, owner: str, original: Upload) -> tuple[str, str]:
    try:
        identity, status = client.upload_result(original)
        label = "UPLOADED" if status == "created" else "EXISTING"
    except UploadOutcomeUnknown as error:
        # Only retry the lookup. The original POST may already have committed.
        try:
            match = existing_assets(client, [original]).get(original.checksum)
        except (ValidationError, ValueError) as lookup_error:
            raise ValidationError(
                f"Upload outcome unknown. Lookup failed: {lookup_error}"
            ) from error
        if match is None:
            raise ValidationError(
                "Upload outcome unknown. Check Immich before retrying."
            ) from error
        identity, label = match, "RECONCILED"
    verify(client, owner, original, identity)
    return identity, label


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True, type=Path, help="Account INI file")
    parser.add_argument(
        "--dry-run", action="store_true", help="Check local files and config offline"
    )
    parser.add_argument("--timeout", type=float, default=120, help="Socket timeout in seconds")
    parser.add_argument("files", nargs="+", type=Path, metavar="FILE")
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be a positive finite number")
    key = ""
    path = args.config
    try:
        server, key = load_config(path.expanduser())
        client = AssetUploadClient(server, key, args.timeout)
        originals = []
        for path in dict.fromkeys(args.files):
            originals.append(prepare(path))
        if args.dry_run:
            labels: dict[str, str] = {}
            for original in originals:
                label = json.dumps(str(original.path).replace(key, "[REDACTED]"))
                if original.checksum in labels:
                    print(f"Would reuse {labels[original.checksum]} for {label}")
                else:
                    labels[original.checksum] = label
                    print(f"Would upload {label}")
            return 0

        path = args.config
        user = client.read("/users/me")
        owner = asset_id(user.get("id", "") if isinstance(user, dict) else "")
        unique: dict[str, Upload] = {}
        for item in originals:
            unique.setdefault(item.checksum, item)
        ids = existing_assets(client, list(unique.values()))
        for checksum, identity in ids.items():
            path = unique[checksum].path
            verify(client, owner, unique[checksum], identity)
        counts = {"UPLOADED": 0, "EXISTING": 0, "RECONCILED": 0}
        for original in originals:
            path = original.path
            if original.checksum in ids:
                if prepare(path).checksum != original.checksum:
                    raise ValidationError("Duplicate changed after preflight.")
                result = "EXISTING"
            else:
                ids[original.checksum], result = send(client, owner, original)
            label = json.dumps(str(path).replace(key, "[REDACTED]"))
            identity = ids[original.checksum].replace(key, "[REDACTED]")
            counts[result] += 1
            print(f"{result} {label} -> {identity}", flush=True)
        print(
            f"{len(originals)} processed, {counts['UPLOADED']} uploaded, "
            f"{counts['EXISTING']} existing, {counts['RECONCILED']} reconciled"
        )
    except (ConfigError, ValidationError, OSError, ValueError, OverflowError) as error:
        message = f"{path}: {error}"
        if key:
            message = message.replace(key, "[REDACTED]")
        print("Error: " + json.dumps(message), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0
