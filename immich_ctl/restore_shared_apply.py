"""Apply an offline shared plan using each contributor's destination credentials."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tomllib
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from immich_ctl.album import BATCH_SIZE, AlbumClient, PermissionRejected, asset_id, owned_album
from immich_ctl.config import load_config
from immich_ctl.folder_validate import ValidationError
from immich_ctl.restore_apply import check_album_recovery, mapped_ids, open_state, record
from immich_ctl.restore_progress import Progress
from immich_ctl.restore_relationships import ensure_cover
from immich_ctl.snapshot import album_users, asset_record, search_assets

if TYPE_CHECKING:
    from immich_ctl.restore_shared import Account, PlannedAlbum


def connect(users: dict[str, Account]) -> dict[str, AlbumClient]:
    clients = {}
    for source, user in users.items():
        if user.config is None:
            raise ValidationError(f"{user.label}: supply a destination INI path.")
        server, key = load_config(user.config)
        if server != user.server:
            raise ValidationError(f"{user.label}: destination server mismatch.")
        clients[source] = AlbumClient(server, key, 120)
    for source, client in clients.items():
        if client.read("/users/me")["id"] != users[source].destination:
            raise ValidationError(f"{users[source].label}: destination account mismatch.")
    return clients


def verify_assets(
    users: dict[str, Account],
    clients: dict[str, AlbumClient],
    plan: dict[str, PlannedAlbum],
    quiet: bool,
) -> None:
    remaining = {
        new for item in plan.values() for pairs in item.contributions.values() for _, new in pairs
    }
    total = len(remaining)
    progress = Progress("Verifying shared originals", quiet, total)
    for item in plan.values():
        for source, pairs in item.contributions.items():
            user = users[source]
            for old, new in pairs:
                if new not in remaining:
                    continue
                data = clients[source].read("/assets/" + new)
                actual = asset_record(data, user.destination)
                expected = user.inventory[old]
                if (
                    actual["id"] != new
                    or actual["owner_id"] != user.destination
                    or actual["is_trashed"] is not False
                    or actual["checksum_kind"] != "content"
                    or actual["checksum"] != expected["checksum"]
                    or actual["visibility"] != expected["visibility"]
                ):
                    raise ValidationError(f"{user.label}: destination asset {new} changed.")
                remaining.remove(new)
                progress.update(total - len(remaining))


def roles(client: AlbumClient, target: str, owner: str) -> dict[str, str]:
    data = owned_album(client.read("/albums/" + target), owner)
    if data["id"] != target:
        raise ValidationError(f"Unexpected album for {target}.")
    return {u["user_id"]: u["role"] for u in album_users(data["albumUsers"]) or []}


def inspect_album(
    client: AlbumClient,
    users: dict[str, Account],
    item: PlannedAlbum,
    target: str,
    *,
    complete: bool = False,
    expected_cover: str | None = None,
) -> tuple[dict[str, str], set[str]]:
    album = item.album
    owner = users[album.owner].destination
    data = owned_album(client.read("/albums/" + target), owner)
    if (
        data["id"] != target
        or data.get("hasSharedLink") is not False
        or data["albumName"] != album.title
        or (data.get("description") or None) != (album.description or None)
    ):
        raise ValidationError(f"Unexpected destination metadata or public link for album {target}.")
    if expected_cover is not None and data.get("albumThumbnailAssetId") != expected_cover:
        raise ValidationError(f"Previously verified cover changed for album {target}.")
    actual = {u["user_id"]: u["role"] for u in album_users(data["albumUsers"]) or []}
    expected = {users[k].destination: v for k, v in album.roles.items()}
    if (
        actual.get(owner) != "owner"
        or not actual.items() <= expected.items()
        or (complete and actual != expected)
    ):
        raise ValidationError(f"Unexpected participants or roles for album {target}.")
    members = {a["id"] for a in search_assets(client, target)}
    wanted = {new for pairs in item.contributions.values() for _, new in pairs}
    if not members <= wanted or ((complete or item.existing) and members != wanted):
        raise ValidationError(f"Unexpected membership for album {target}.")
    return actual, members


def add_assets(client: AlbumClient, target: str, missing: list[str]) -> None:
    for start in range(0, len(missing), BATCH_SIZE):
        batch = missing[start : start + BATCH_SIZE]
        result = client.request("PUT", f"/albums/{target}/assets", {"ids": batch})
        if not isinstance(result, list) or sorted(row["id"] for row in result) != sorted(batch):
            raise ValidationError(f"Missing or unexpected member results for {target}.")
        for row in result:
            if row.get("success") is not True and row.get("error") != "duplicate":
                raise ValidationError(
                    f"Could not add {row['id']} to {target}. Check contributor access."
                )


def save_grant(db: sqlite3.Connection, user: Account, target: str, viewer: str) -> None:
    # Save enough information to revoke access even if the individual backups disappear.
    context = json.dumps([user.label, user.server, user.destination, viewer])
    with db:
        db.executemany(
            "INSERT INTO restore_ids VALUES (?, ?, ?)",
            [("temporary", target, viewer), ("temporary-owner", target, context)],
        )


def clear_grant(db: sqlite3.Connection, target: str) -> None:
    with db:
        db.execute(
            "DELETE FROM restore_ids WHERE kind IN ('temporary','temporary-owner') AND source=?",
            (target,),
        )


def recover_pending(
    state: Path, config: Path | None, owner_ini: Path | None, confirm: list[str] | None
) -> bool:
    """Repair a journalled grant before loading snapshots or unrelated credentials."""
    if not state.is_file() or not state.stat().st_size:
        if owner_ini:
            raise ValidationError("Shared recovery state not found.")
        return False
    if state.resolve() != state or state.stat().st_nlink != 1:
        raise ValidationError("Shared state must be a private regular file.")
    try:
        # Probe read-only. Recheck the grant under the regular exclusive restore lock.
        with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as probe:
            if not mapped_ids(probe, "temporary-owner"):
                if owner_ini:
                    raise ValidationError(
                        "No pending owner recovery record. Use normal resume for older state."
                    )
                return False
            ((identity,),) = probe.execute("SELECT id FROM restore_identity")
    except sqlite3.Error as error:
        raise ValidationError("Cannot read shared recovery state.") from error
    with open_state(state, identity, identity) as db:
        ((target, context),) = mapped_ids(db, "temporary-owner").items()
        target = asset_id(target)
        label, server, owner, viewer = json.loads(context or "")
        owner, viewer = asset_id(owner), asset_id(viewer)
        if (
            mapped_ids(db, "temporary") != {target: viewer}
            or target not in mapped_ids(db, "album").values()
        ):
            raise ValidationError("Invalid temporary editor recovery state.")
        if confirm and list(map(asset_id, confirm)) != [target, viewer]:
            raise ValidationError("No matching temporary editor recovery record.")
        if owner_ini is None:
            assert config is not None
            config = config.expanduser()
            with config.open("rb") as stream:
                entries = tomllib.load(stream)["accounts"]
            owner_ini = config.parent / entries[label]["destination"]
        endpoint, key = load_config(owner_ini.expanduser())
        if endpoint != server:
            raise ValidationError("Recovery destination server mismatch.")
        client = AlbumClient(endpoint, key, 120)
        if client.read("/users/me")["id"] != owner:
            raise ValidationError("Recovery destination account mismatch.")
        restore_viewer(db, client, owner, target, viewer, confirmed=confirm is not None)
        print(f"Verified viewer {viewer} on album {target}.")
        return True


def restore_viewer(
    db: sqlite3.Connection,
    client: AlbumClient,
    owner: str,
    target: str,
    viewer: str,
    *,
    promoted: bool = False,
    confirmed: bool = False,
) -> None:
    try:
        # An ambiguous PUT may still commit after a read reports viewer.
        if promoted or roles(client, target, owner).get(viewer) == "editor":
            client.request("PUT", f"/albums/{target}/user/{viewer}", {"role": "viewer"})
        elif not confirmed:
            raise ValidationError("Promotion outcome unknown.")
        if roles(client, target, owner).get(viewer) != "viewer":
            raise ValidationError("Viewer access was not confirmed.")
        clear_grant(db, target)
    except Exception as error:
        raise ValidationError(
            f"Check temporary editor access immediately for user {viewer} on album {target}. "
            "Resume with the same state. Only after confirming the promotion request has settled "
            f"and access is viewer, use --confirm-viewer {target} {viewer}."
        ) from error


def reconcile(
    db: sqlite3.Connection,
    users: dict[str, Account],
    clients: dict[str, AlbumClient],
    item: PlannedAlbum,
    target: str,
    allow_editor: bool,
) -> None:
    album = item.album
    client = clients[album.owner]
    owner = users[album.owner].destination
    current, members = inspect_album(client, users, item, target)
    for source, role in album.roles.items():
        participant = users[source].destination
        if participant not in current:
            client.request(
                "PUT",
                f"/albums/{target}/users",
                {"albumUsers": [{"userId": participant, "role": role}]},
            )
        missing = [new for _, new in item.contributions.get(source, []) if new not in members]
        if role == "viewer" and missing:
            if not allow_editor:
                raise ValidationError("A contributing viewer needs --allow-temporary-editor.")
            if roles(client, target, owner).get(participant) != "viewer":
                raise ValidationError(f"Expected viewer access before promotion on {target}.")
            save_grant(db, users[album.owner], target, participant)
            try:
                client.request("PUT", f"/albums/{target}/user/{participant}", {"role": "editor"})
            except PermissionRejected:
                # No grant was made. Preserve the actual HTTP denial for the operator.
                clear_grant(db, target)
                raise
            except BaseException:
                restore_viewer(db, client, owner, target, participant)
                raise
            try:
                add_assets(clients[source], target, missing)
            finally:
                restore_viewer(db, client, owner, target, participant, promoted=True)
        else:
            add_assets(clients[source], target, missing)
    inspect_album(client, users, item, target, complete=True)


def apply_shared(
    users: dict[str, Account],
    plan: dict[str, PlannedAlbum],
    state: Path,
    allow_editor: bool,
    adopt: str | None,
    retry: str | None,
    *,
    confirm_viewer: list[str] | None = None,
    selection: set[str] | None = None,
    quiet: bool = True,
) -> None:
    identity = hashlib.sha256(
        json.dumps(["shared-v1", sorted(u.digest for u in users.values())]).encode()
    ).hexdigest()
    with open_state(state, identity, identity) as db:
        saved = mapped_ids(db, "album")
        covers = mapped_ids(db, "cover")
        verified_covers = set(covers)
        for user in users.values():
            verified_covers.update(user.verified_covers)
        done = mapped_ids(db, "verified")
        if adopt is not None:
            adopt = asset_id(adopt)
        pending = check_album_recovery(saved, adopt, retry)
        if pending and selection is not None and pending not in selection:
            raise ValidationError(f"Resolve pending creation for {pending} first.")
        if pending and adopt:
            saved[pending] = adopt
        if not saved.keys() <= plan.keys() or not done.keys() <= plan.keys():
            raise ValidationError("Unexpected shared album state.")
        known = {target for user in users.values() for target in user.albums.values()}
        for old, new in saved.items():
            if new is not None and asset_id(new) != new:
                raise ValidationError("Invalid shared album mapping. Expected a canonical UUID.")
            if plan[old].existing or new in known:
                raise ValidationError("Destination album already mapped.")
            if new is not None:
                known.add(new)
        targets = {old: item.existing or saved.get(old) for old, item in plan.items()}
        if any(not target or targets.get(old) != target for old, target in covers.items()):
            raise ValidationError("Shared cover mapping differs from its album.")
        # Repair an interrupted temporary grant before processing any new changes.
        temporary = mapped_ids(db, "temporary")
        if confirm_viewer is not None:
            album_id, viewer_id = map(asset_id, confirm_viewer)
            if temporary != {album_id: viewer_id}:
                raise ValidationError("No matching temporary editor recovery record.")
        for temporary_album, viewer in temporary.items():
            matches = [
                item
                for old, item in plan.items()
                if targets[old] == temporary_album
                and any(
                    users[s].destination == viewer and role == "viewer"
                    for s, role in item.album.roles.items()
                )
            ]
            if not viewer or len(matches) != 1:
                raise ValidationError("Invalid temporary editor recovery state.")
            owner = matches[0].album.owner
            recovery_client = connect({owner: users[owner]})[owner]
            restore_viewer(
                db,
                recovery_client,
                users[owner].destination,
                temporary_album,
                viewer,
                confirmed=confirm_viewer is not None,
            )
        if confirm_viewer is not None:
            print("Viewer access verified. Resume shared restore without --confirm-viewer.")
            return
        if any(not target or targets[old] != target for old, target in done.items()):
            raise ValidationError("Verified album mapping changed.")
        kinds = {row[0] for row in db.execute("SELECT DISTINCT kind FROM restore_ids")}
        if kinds - {"album", "cover", "verified"}:
            raise ValidationError("Unexpected shared album state.")
        if selection is not None:
            plan = {old: item for old, item in plan.items() if old in selection}
        clients = connect(users)
        verify_assets(users, clients, plan, quiet)
        # Check every mapped album and contribution before the first new write.
        inventories: dict[str, list] = {}
        for old, item in plan.items():
            owner = item.album.owner
            target = targets[old]
            members: set[str] = set()
            if target:
                participants, members = inspect_album(
                    clients[owner],
                    users,
                    item,
                    target,
                    complete=old in done,
                    expected_cover=item.destination_cover if old in verified_covers else None,
                )
                if old == pending and (members or len(participants) != 1):
                    raise ValidationError("Only an empty private album can be adopted.")
            else:
                if owner not in inventories:
                    inventories[owner] = clients[owner].read("/albums?isOwned=true")
                if any(
                    row["albumName"] == item.album.title and row["id"] not in known
                    for row in inventories[owner]
                ):
                    raise ValidationError(
                        f"Unmapped album named {item.album.title!r}. Check the shared state file."
                    )
            for source, pairs in item.contributions.items():
                if (
                    item.album.roles[source] == "viewer"
                    and not allow_editor
                    and any(new not in members for _, new in pairs)
                ):
                    raise ValidationError("A contributing viewer needs --allow-temporary-editor.")
        if pending and adopt:
            record(db, "album", pending, saved[pending])
        for old, item in plan.items():
            target = targets[old]
            if old not in done:
                if not target:
                    record(db, "album", old, None)
                    try:
                        result = clients[item.album.owner].request(
                            "POST",
                            "/albums",
                            {
                                "albumName": item.album.title,
                                "description": item.album.description or None,
                                "assetIds": [],
                            },
                        )
                        target = asset_id(
                            owned_album(result, users[item.album.owner].destination)["id"]
                        )
                        if target in known:
                            raise ValidationError("Unexpected existing album.")
                    except Exception as error:
                        raise ValidationError(
                            f"Creation outcome unknown for {old}. Inspect destination before resuming with --adopt-album or --retry-pending-album."
                        ) from error
                    known.add(target)
                    record(db, "album", old, target)
                reconcile(db, users, clients, item, target, allow_editor)
            assert target is not None
            cover = item.destination_cover
            if cover is not None:
                ensure_cover(
                    clients[item.album.owner],
                    users[item.album.owner].destination,
                    target,
                    cover,
                    verified=old in verified_covers,
                )
                if old not in covers:
                    record(db, "cover", old, target)
            if old not in done:
                record(db, "verified", old, target)
            print(f"Verified shared album {item.album.title!r} ({target}).")
