"""Apply a verified restore plan and persist the destination identities."""

import base64
import fcntl
import hashlib
import json
import os
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError
from urllib.request import Request

from immich_ctl.album import AlbumClient, asset_id, owned_album
from immich_ctl.config import load_config
from immich_ctl.folder_validate import RESPONSE_LIMIT, ValidationError, timestamp
from immich_ctl.restore_progress import Progress
from immich_ctl.restore_relationships import ensure_cover, restore_stacks
from immich_ctl.snapshot import search_assets

if TYPE_CHECKING:
    from immich_ctl.restore import RestorePlan


@dataclass(frozen=True)
class Upload:
    path: Path
    checksum: str
    fields: dict[str, str]

    @property
    def encoded_checksum(self) -> str:
        return base64.b64encode(bytes.fromhex(self.checksum)).decode()


def upload_from_backup(
    path: Path, checksum: str, asset: dict[str, Any], identity: str, owner: str
) -> Upload:
    sidecar = path.with_name(path.name + ".json")
    metadata = json.loads(sidecar.read_bytes())
    if (
        not isinstance(metadata, dict)
        or asset_id(metadata.get("id", "")) != identity
        or metadata.get("ownerId") != owner
    ):
        raise ValueError(f"Sidecar identity or owner does not match for {identity}.")
    filename = asset.get("original_filename")
    if filename is None:
        filename = metadata.get("originalFileName")
    if not isinstance(filename, str) or not filename or any(c in filename for c in "\r\n\0"):
        raise ValueError(f"Invalid original filename for {identity}.")
    snapshot_created = asset.get("file_created_at")
    if snapshot_created is None:
        created = timestamp(metadata.get("fileCreatedAt"))
        if created is None:
            raise ValueError(f"Invalid fileCreatedAt in the sidecar for {identity}.")
    else:
        created = timestamp(snapshot_created)
        if created is None:
            raise ValueError(f"Invalid file_created_at in the snapshot for {identity}.")
    modified = timestamp(metadata.get("fileModifiedAt"))
    if modified is None:
        raise ValueError(f"Invalid fileModifiedAt in the sidecar for {identity}.")
    fields = {
        "filename": filename,
        "fileCreatedAt": created.isoformat(),
        "fileModifiedAt": modified.isoformat(),
    }
    visibility = asset.get("visibility")
    if visibility not in ("timeline", "hidden", "archive"):
        raise ValueError(f"Unsupported or missing snapshot visibility for {identity}.")
    fields["visibility"] = visibility
    favorite = asset.get("is_favorite")
    if favorite is not None:
        if type(favorite) is not bool:
            raise ValueError(f"Invalid snapshot favourite flag for {identity}.")
        fields["isFavorite"] = "true" if favorite else "false"
    return Upload(path, checksum, fields)


class RestoreClient(AlbumClient):
    def upload(self, original: Upload, motion: str | None) -> str:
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
            try:
                with self.opener.open(request, timeout=self.timeout) as response:
                    if response.status not in (200, 201):
                        raise ValidationError("Unexpected upload response status.")
                    payload = response.read(RESPONSE_LIMIT + 1)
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
                    raise ValidationError(
                        f"Upload returned HTTP {error.code}. Outcome unknown. Resume to check the destination."
                    ) from None
                raise ValidationError(f"Upload returned HTTP {error.code}.") from None
            except (OSError, HTTPException):
                raise ValidationError(
                    "Upload outcome unknown. Resume to check the destination."
                ) from None
        if len(payload) > RESPONSE_LIMIT:
            raise ValidationError("Upload response too large. Resume to check the destination.")
        try:
            return asset_id(json.loads(payload)["id"])
        except (ValueError, KeyError, TypeError):
            raise ValidationError(
                "Invalid upload response. Resume to check the destination."
            ) from None


def check_integrity(db: sqlite3.Connection) -> None:
    if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
        raise ValueError("Restore state failed SQLite integrity checks.")


@contextmanager
def open_state(path: Path, identity: str, legacy_identity: str) -> Iterator[sqlite3.Connection]:
    # Keep an exclusive advisory lock across commits and network requests.
    if path.resolve() != path:
        raise ValueError("Restore state must have no symlink components.")
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        descriptor = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        new = True
    except FileExistsError:
        descriptor = os.open(path, flags)
        new = False
    try:
        if not path.is_file() or os.fstat(descriptor).st_nlink != 1:
            raise ValueError("Restore state must be a private regular file with no hard links.")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another restore is using this state file.") from None
        if not new and not os.fstat(descriptor).st_size:
            raise ValueError("Existing restore state is empty. Check the journal before resuming.")
        with closing(sqlite3.connect(path)) as db:
            if not new:
                check_integrity(db)
            tables = {
                name
                for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            if not new and tables - {"restore_complete"} != {"restore_identity", "restore_ids"}:
                raise ValueError("Existing SQLite file is not an immich-restore state file.")
            os.fchmod(descriptor, 0o600)
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS restore_complete (server TEXT, owner TEXT, digest TEXT)"
                )
                db.execute("CREATE TABLE IF NOT EXISTS restore_identity (id TEXT NOT NULL)")
                saved = db.execute("SELECT id FROM restore_identity").fetchall()
                if new:
                    db.execute("INSERT INTO restore_identity VALUES (?)", (identity,))
                elif saved not in ([(identity,)], [(legacy_identity,)]):
                    raise ValueError("Restore state belongs to a different plan or destination.")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS restore_ids (kind TEXT NOT NULL, source TEXT NOT NULL,"
                    " destination TEXT, PRIMARY KEY (kind, source), UNIQUE (kind, destination))"
                )
            yield db
    except sqlite3.Error as error:
        raise ValueError(f"Cannot use restore state: {error}") from None
    finally:
        os.close(descriptor)


def record(db: sqlite3.Connection, kind: str, source: str, destination: str | None) -> None:
    with db:
        db.execute(
            "INSERT INTO restore_ids VALUES (?, ?, ?) "
            "ON CONFLICT (kind, source) DO UPDATE SET destination = excluded.destination",
            (kind, source, destination),
        )


def mapped_ids(db: sqlite3.Connection, kind: str) -> dict[str, str | None]:
    return dict(db.execute("SELECT source, destination FROM restore_ids WHERE kind = ?", (kind,)))


def restore_originals(
    plan: "RestorePlan",
    uploads: dict[str, Upload],
    client: RestoreClient,
    owner: str,
    db: sqlite3.Connection,
    quiet: bool,
) -> dict[str, str]:
    wanted = {item.encoded_checksum for item in uploads.values()}
    existing = {}
    scan = Progress("Scanning destination assets", quiet)
    for asset in scan.track(search_assets(client)):
        checksum = asset.get("checksum")
        if asset.get("ownerId") != owner or checksum not in wanted:
            continue
        if checksum in existing or asset["isTrashed"]:
            raise ValidationError("Ambiguous or trashed destination original matches the backup.")
        existing[checksum] = asset
    saved = mapped_ids(db, "asset")
    for identity, destination in saved.items():
        info = existing.get(uploads[identity].encoded_checksum)
        if info is None or info["id"] != destination:
            raise ValidationError(
                f"Saved destination asset for {identity} is missing or has changed."
            )
    mapping: dict[str, str] = {}
    uploaded = 0
    progress = Progress("Restoring originals", quiet, len(uploads))
    for identity in sorted(uploads, key=lambda value: (value in plan.motion_ids, value)):
        original = uploads[identity]
        motion = mapping[plan.motion_ids[identity]] if identity in plan.motion_ids else None
        info = existing.get(original.encoded_checksum)
        if info is None:
            destination = client.upload(original, motion)
            info = client.read(f"/assets/{destination}")
            if info["id"] != destination:
                raise ValidationError(f"Unexpected destination asset ID for {identity}.")
            uploaded += 1
        destination = asset_id(info["id"])
        if (
            info["ownerId"] != owner
            or info["checksum"] != original.encoded_checksum
            or info["isTrashed"]
            or info["visibility"] != original.fields["visibility"]
            or info.get("originalFileName") != original.fields["filename"]
            or info.get("livePhotoVideoId") != motion
        ):
            raise ValidationError(
                f"Destination ownership, checksum, filename, visibility or motion link mismatch for {identity}."
            )
        favorite = original.fields.get("isFavorite")
        if favorite is not None and info.get("isFavorite") is not (favorite == "true"):
            raise ValidationError(f"Destination favourite state mismatch for {identity}.")
        if identity not in saved:
            record(db, "asset", identity, destination)
        mapping[identity] = destination
        progress.update(len(mapping), uploaded=uploaded)
    print(f"Verified {len(mapping)} destination originals ({uploaded} uploaded).")
    return mapping


def verify_album(
    client: RestoreClient,
    owner: str,
    destination: str,
    name: str,
    members: set[str],
    description: str | None,
) -> None:
    album = owned_album(client.read(f"/albums/{destination}"), owner)
    actual = {asset_id(row["id"]) for row in search_assets(client, destination)}
    if (
        album["id"] != destination
        or album["albumName"] != name
        or (album.get("description") or None) != (description or None)
        or actual != members
    ):
        raise ValidationError(
            f"Destination album {destination} differs from the plan for {name!r}."
        )


def check_album_recovery(
    saved: dict[str, str | None], adopt: str | None, retry: str | None
) -> str | None:
    pending = [identity for identity, destination in saved.items() if destination is None]
    if not pending:
        if adopt is not None or retry is not None:
            raise ValidationError("There is no pending album creation to resolve.")
        return None
    if len(pending) != 1:
        raise ValidationError("Multiple pending albums in restore state.")
    (identity,) = pending
    if adopt is None and retry != identity:
        raise ValidationError(
            f"Creation outcome unknown for source album {identity}. Inspect the destination. "
            "Use --adopt-album with the ID of the created album, or --retry-pending-album "
            "with the source ID if you have confirmed no album was created."
        )
    if adopt is not None and adopt in saved.values():
        raise ValidationError("That destination album is already mapped.")
    return identity


def restore_albums(
    plan: "RestorePlan",
    client: RestoreClient,
    owner: str,
    db: sqlite3.Connection,
    mapping: dict[str, str],
    saved: dict[str, str | None],
    pending: str | None,
    adopt: str | None,
) -> None:
    if pending is not None and adopt is not None:
        name, source_members = plan.albums[pending]
        verify_album(
            client,
            owner,
            adopt,
            name,
            {mapping[value] for value in source_members},
            plan.descriptions[pending],
        )
        record(db, "album", pending, adopt)
        saved[pending] = adopt

    covers = mapped_ids(db, "cover")
    for identity, (name, source_members) in plan.albums.items():
        members = {mapping[value] for value in source_members}
        destination = saved.get(identity)
        if destination is None:
            record(db, "album", identity, None)
            album = owned_album(
                client.request(
                    "POST",
                    "/albums",
                    {
                        "albumName": name,
                        "description": plan.descriptions[identity] or None,
                        "assetIds": sorted(members),
                    },
                ),
                owner,
            )
            destination = asset_id(album["id"])
            record(db, "album", identity, destination)
        verify_album(client, owner, destination, name, members, plan.descriptions[identity])
        if identity in plan.covers:
            cover = mapping[plan.covers[identity]]
            ensure_cover(client, owner, destination, cover, verified=identity in covers)
            if identity not in covers:
                record(db, "cover", identity, destination)
        print(f"Verified album {name!r} ({len(members)} members).")


def completion_digest(
    db: sqlite3.Connection, server: str, owner: str, snapshot: str, *, shared: bool = False
) -> str:
    """Bind the exact snapshot, verified destination and final mapping for offline reuse."""
    ((identity,),) = db.execute("SELECT id FROM restore_identity")
    digest = hashlib.sha256(json.dumps([identity, server, owner, snapshot]).encode())
    for row in db.execute(
        "SELECT kind, source, destination FROM restore_ids ORDER BY kind, source"
    ):
        # Older shared journals depend only on the original asset and album mappings.
        if not shared or row[0] in {"asset", "album"}:
            digest.update(json.dumps(row).encode())
    return digest.hexdigest()


def check_progress(
    db: sqlite3.Connection,
    plan: "RestorePlan",
    server: str,
    owner: str,
    albums: dict[str, str | None],
) -> None:
    completed = db.execute("SELECT server, owner, digest FROM restore_complete").fetchall()
    snapshot = mapped_ids(db, "snapshot")
    if completed:
        # New journals retain the original hash so equivalent, reordered plans
        # can be resumed. Older journals need the original snapshot once.
        original = snapshot.get("sha256", plan.snapshot_digest)
        if not original or completed != [
            (server, owner, completion_digest(db, server, owner, original))
        ]:
            raise ValidationError(
                "Completed restore state is inconsistent. Check the journal and original snapshot."
            )
    elif snapshot:
        raise ValidationError("Restore state is missing its completion record.")

    # Legacy journals lack the unique constraint on (kind, destination).
    destinations = [target for target in albums.values() if target is not None]
    if len(set(destinations)) != len(destinations):
        raise ValidationError("Duplicate destination album in restore state.")

    allowed: dict[str, dict[str, Any]] = {
        "asset": plan.uploads,
        "album": plan.albums,
        "stack": plan.stacks,
        "cover": plan.covers,
    }
    for kind, source, target in db.execute("SELECT kind, source, destination FROM restore_ids"):
        if kind in ("relationships", "snapshot"):
            continue
        if kind not in allowed or source not in allowed[kind]:
            raise ValidationError("Unexpected mapping in restore state.")
        if kind == "album" and target is None:
            continue
        if (
            not target
            or asset_id(target) != target
            or (kind == "cover" and albums.get(source) != target)
        ):
            raise ValidationError(f"Invalid {kind} mapping in restore state.")
    if not mapped_ids(db, "relationships") and (mapped_ids(db, "stack") or mapped_ids(db, "cover")):
        raise ValidationError("Missing relationship plan in restore state.")


def apply_restore(
    plan: "RestorePlan",
    config: Path,
    state: Path,
    adopt: str | None,
    retry: str | None,
    *,
    quiet: bool = True,
) -> None:
    uploads = plan.uploads
    server, key = load_config(config)
    client = RestoreClient(server, key, 120)
    try:
        owner = asset_id(client.read("/users/me")["id"])
        if owner == plan.account_id:
            raise ValidationError("The destination account is the source account.")

        def plan_identity(*, include_favorites: bool) -> str:
            upload_fields = {
                identity: (
                    upload.checksum,
                    {
                        name: value
                        for name, value in upload.fields.items()
                        if include_favorites or name != "isFavorite"
                    },
                )
                for identity, upload in uploads.items()
            }
            return hashlib.sha256(
                json.dumps(
                    [
                        1,
                        server,
                        owner,
                        plan.account_id,
                        upload_fields,
                        plan.motion_ids,
                        plan.albums,
                        plan.descriptions,
                    ],
                    sort_keys=True,
                ).encode()
            ).hexdigest()

        identity = plan_identity(include_favorites=True)
        with open_state(state, identity, plan_identity(include_favorites=False)) as db:
            relationships = hashlib.sha256(
                json.dumps([plan.covers, plan.stacks], sort_keys=True).encode()
            ).hexdigest()
            binding = mapped_ids(db, "relationships")
            if binding and binding != {"plan": relationships}:
                raise ValidationError("Restore state belongs to a different cover or stack plan.")
            saved_albums = mapped_ids(db, "album")
            check_progress(db, plan, server, owner, saved_albums)
            pending = check_album_recovery(saved_albums, adopt, retry)
            with db:
                db.execute("UPDATE restore_identity SET id = ?", (identity,))
                db.execute("DELETE FROM restore_complete")
                db.execute("DELETE FROM restore_ids WHERE kind='snapshot'")
            if not binding:
                record(db, "relationships", "plan", relationships)
            mapping = restore_originals(plan, uploads, client, owner, db, quiet)
            saved_stacks = mapped_ids(db, "stack")
            stacks = restore_stacks(client, plan.stacks, mapping, saved_stacks)
            for old, target in stacks.items():
                if old not in saved_stacks:
                    record(db, "stack", old, target)
            if stacks:
                print(f"Verified {len(stacks)} destination stacks.")
            restore_albums(plan, client, owner, db, mapping, saved_albums, pending, adopt)
            if plan.snapshot_digest is not None:
                with db:
                    db.execute(
                        "INSERT INTO restore_ids VALUES ('snapshot', 'sha256', ?)",
                        (plan.snapshot_digest,),
                    )
                    digest = completion_digest(db, server, owner, plan.snapshot_digest)
                    db.execute(
                        "INSERT INTO restore_complete VALUES (?, ?, ?)", (server, owner, digest)
                    )
    except (ValidationError, OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise ValidationError(str(error).replace(key, "[REDACTED]")) from None
