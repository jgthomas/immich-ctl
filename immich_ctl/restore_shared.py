"""Preview or apply shared album reconciliation from completed individual restores."""

import argparse
import fcntl
import hashlib
import json
import sqlite3
import sys
import tomllib
from contextlib import closing
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Any

from immich_ctl.album import asset_id
from immich_ctl.config import ConfigError
from immich_ctl.folder_validate import ValidationError
from immich_ctl.restore import by_id
from immich_ctl.restore_apply import check_integrity, completion_digest, mapped_ids
from immich_ctl.restore_relationships import active_album, album_cover
from immich_ctl.restore_shared_apply import apply_shared, recover_pending


@dataclass
class Account:
    label: str
    source: str
    destination: str
    origin: str
    server: str
    assets: dict[str, str]
    albums: dict[str, str]
    inventory: dict[str, dict[str, Any]]
    snapshots: dict[str, dict[str, Any]]
    digest: str
    config: Path | None = None
    verified_covers: set[str] = field(default_factory=set)


@dataclass
class Album:
    title: str
    description: str | None
    owner: str
    roles: dict[str, str]
    members: set[str]
    cover: str | None = None


def read_account(label: str, snapshot: Path, state: Path) -> Account:
    raw = snapshot.read_bytes()
    data = json.loads(raw)
    source = asset_id(data["account_id"])
    origin = data["server"]
    if not isinstance(origin, str) or not origin:
        raise ValueError("Missing source server.")
    if not state.is_file() or state.is_symlink():
        raise ValueError(f"Expected a regular state file at {state}.")
    with (
        state.open("rb") as handle,
        closing(sqlite3.connect(state.absolute().as_uri() + "?mode=ro", uri=True)) as db,
    ):
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        db.execute("BEGIN")
        check_integrity(db)
        try:
            ((server, owner, digest),) = db.execute(
                "SELECT server, owner, digest FROM restore_complete"
            )
        except (sqlite3.OperationalError, ValueError) as error:
            raise ValueError(
                "Need a completed full restore. Repeat immich-restore with its original state file."
            ) from error
        if completion_digest(db, server, owner, hashlib.sha256(raw).hexdigest()) != digest:
            raise ValueError("Snapshot or saved mappings differ from the completed restore.")
        digest = completion_digest(db, server, owner, hashlib.sha256(raw).hexdigest(), shared=True)
        assets = {asset_id(k): asset_id(v) for k, v in mapped_ids(db, "asset").items() if v}
        albums = {asset_id(k): asset_id(v) for k, v in mapped_ids(db, "album").items() if v}
        covers = mapped_ids(db, "cover")
        if any(not target or albums.get(old) != target for old, target in covers.items()):
            raise ValueError("Individual cover mapping differs from its album.")
    inventory = by_id(data["assets"])
    for asset in inventory.values():
        asset["owner_id"] = asset_id(asset["owner_id"])
    expected = {i for i, a in inventory.items() if a["owner_id"] == source and not a["is_trashed"]}
    if assets.keys() != expected:
        raise ValueError("Incomplete owned asset mappings.")
    return Account(
        label,
        source,
        asset_id(owner),
        origin,
        server,
        assets,
        albums,
        inventory,
        by_id(data["albums"]),
        digest,
        verified_covers=set(covers),
    )


def accounts(config: Path, shared_state: Path | None = None) -> dict[str, Account]:
    with config.open("rb") as stream:
        entries = tomllib.load(stream)["accounts"]
    if not isinstance(entries, dict) or len(entries) < 2:
        raise ValueError("Supply at least two restored accounts.")
    result: dict[str, Account] = {}
    for label, entry in entries.items():
        if not isinstance(entry, dict) or set(entry) - {"destination"} != {"snapshot", "state"}:
            raise ValueError(
                f"{label}: expected snapshot and state paths, plus optional destination."
            )
        try:
            paths = {key: config.parent / value for key, value in entry.items()}
            if shared_state and shared_state.resolve() in {
                p.resolve() for p in [config, *paths.values()]
            }:
                raise ValueError("Shared state must be separate from all inputs.")
            user = read_account(label, paths["snapshot"], paths["state"])
            user.config = paths.get("destination")
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
            raise ValueError(f"{label}: {error}") from error
        result[user.source] = user
    if len(result) != len(entries) or len({u.destination for u in result.values()}) != len(result):
        raise ValueError("Repeated source or destination account.")
    if result.keys() & {u.destination for u in result.values()}:
        raise ValueError("Destination account overlaps a source account.")
    if len({(u.origin, u.server) for u in result.values()}) != 1:
        raise ValueError("Accounts must share one source and one destination server.")
    for kind in ("assets", "albums"):
        values = [v for u in result.values() for v in getattr(u, kind).values()]
        if len(set(values)) != len(values):
            raise ValueError(f"Repeated destination IDs for {kind}.")
    return result


def album_record(row: dict[str, Any]) -> Album:
    roles = {}
    for user in row["users"]:
        identity = asset_id(user["user_id"])
        role = user["role"]
        if identity in roles or role not in ("owner", "editor", "viewer"):
            raise ValueError("Duplicate participant or unknown role.")
        roles[identity] = role
    owners = [k for k, v in roles.items() if v == "owner"]
    if len(owners) != 1:
        raise ValueError("Expected exactly one album owner.")
    owner = owners[0]
    title = row["name"]
    description = row.get("description")
    if (
        not isinstance(title, str)
        or not title.strip()
        or (description is not None and not isinstance(description, str))
    ):
        raise ValueError("Invalid album metadata.")
    members = {asset_id(i) for i in row["asset_ids"]}
    return Album(title, description, owner, roles, members, album_cover(row, members))


@dataclass
class PlannedAlbum:
    album: Album
    existing: str | None
    contributions: dict[str, list[tuple[str, str]]]

    @property
    def destination_cover(self) -> str | None:
        if self.album.cover is None:
            return None
        (cover,) = [
            new
            for pairs in self.contributions.values()
            for source, new in pairs
            if source == self.album.cover
        ]
        return cover


def preview(
    users: dict[str, Account], show_mappings: bool, selection: set[str] | None = None
) -> dict[str, PlannedAlbum] | None:
    plan: dict[str, PlannedAlbum] = {}
    records: dict[str, Album] = {}
    owners: dict[str, str] = {}
    trash: dict[str, bool] = {}
    checksums: dict[str, str] = {}
    for user in users.values():
        print(f"{user.label}: {user.source} -> {user.destination}")
        for identity, asset in user.inventory.items():
            asset_owner = asset["owner_id"]
            if owners.setdefault(identity, asset_owner) != asset_owner:
                raise ValueError(f"Conflicting asset ownership for {identity}.")
            trashed = asset["is_trashed"]
            if trash.setdefault(identity, trashed) != trashed:
                raise ValueError(f"Conflicting trash status for {identity}.")
            # Only content hashes are comparable. A participant may lack a checksum.
            checksum = asset.get("checksum")
            if asset.get("checksum_kind") == "content" and checksum is not None:
                if checksums.setdefault(identity, checksum) != checksum:
                    raise ValueError(f"Conflicting content checksum for {identity}.")
        for identity, row in user.snapshots.items():
            album = album_record(row)
            if records.setdefault(identity, album) != album or user.source not in album.roles:
                raise ValueError(f"Conflicting snapshots for album {identity}.")

    trashed_ids = {key for key, flag in trash.items() if flag}
    blocked = created = reused = 0
    selected = set()
    for identity, album in sorted(records.items()):
        members, album.cover, notice = active_album(sorted(album.members), album.cover, trashed_ids)
        album.members = set(members)
        owner = users.get(album.owner)
        foreign = {m for m in album.members if owners.get(m) != album.owner}
        if len(album.roles) == 1 and not foreign:
            continue
        include = selection is None or identity in selection
        if include:
            selected.add(identity)
            print(f"Album {album.title!r} ({identity})")
            if notice:
                print(f"  Note: {notice}")
        problems = []
        for participant in sorted(album.roles):
            if participant not in users:
                problems.append(f"missing account {participant}")
            elif identity not in users[participant].snapshots:
                problems.append(f"missing album in {users[participant].label}")
        contributions: dict[str, list[tuple[str, str]]] = {}
        for member in members:
            contributor = owners.get(member)
            if contributor is None or contributor not in album.roles:
                problems.append(f"unknown or non-participant owner for {member}")
            elif contributor in users:
                target = users[contributor].assets.get(member)
                if target is None:
                    problems.append(f"unavailable asset {member}")
                else:
                    contributions.setdefault(contributor, []).append((member, target))
        existing = owner.albums.get(identity) if owner else None
        if owner and not problems and bool(existing) == bool(foreign):
            problems.append("unexpected individual album mapping")
        if problems:
            if not include:
                continue
            blocked += 1
            print("  Blocked: " + ", ".join(problems))
            continue
        assert owner is not None
        plan[identity] = PlannedAlbum(album, existing, contributions)
        if not include:
            continue
        if existing:
            reused += 1
            action = f"Reuse {existing}"
        else:
            created += 1
            action = "Create"
        print(f"  {action} as {owner.label} ({len(album.members)} members)")
        if album.cover:
            print(f"  Restore cover from {users[owners[album.cover]].label}")
        for participant, role in sorted(album.roles.items()):
            pairs = contributions.get(participant, [])
            count = len(pairs)
            temporary = " (temporary editor needed)" if role == "viewer" and count else ""
            print(f"  {users[participant].label}: {role}, {count} assets{temporary}")
            if show_mappings:
                for source, destination in pairs:
                    print(f"    {source} -> {destination}")
    if selection is not None and selection != selected:
        raise ValueError(
            "Unknown or private source album: " + ", ".join(sorted(selection - selected))
        )
    print(f"Shared albums: {created} to create, {reused} to reuse, {blocked} blocked.")
    return None if blocked else plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quiet", action="store_true", help="Hide periodic progress on stderr")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--config", type=Path, help="Recovery TOML with snapshot and state paths")
    inputs.add_argument(
        "--recover-viewer",
        type=Path,
        metavar="OWNER_INI",
        help="Only repair pending temporary access using the album owner's credentials",
    )
    parser.add_argument(
        "--album-id",
        action="append",
        type=asset_id,
        help="Limit to a source shared album UUID (repeatable)",
    )
    parser.add_argument(
        "--show-mappings",
        action="store_true",
        help="List source and destination asset IDs by contributor",
    )
    parser.add_argument("--apply", action="store_true", help="Reconcile albums on the destination")
    parser.add_argument("--state", type=Path, help="Separate shared SQLite progress file")
    parser.add_argument(
        "--allow-temporary-editor",
        action="store_true",
        help="Permit contributing viewers to add their own assets",
    )
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument("--adopt-album", metavar="DESTINATION_ID")
    recovery.add_argument("--retry-pending-album", metavar="SOURCE_ID")
    recovery.add_argument(
        "--confirm-viewer",
        nargs=2,
        metavar=("ALBUM_ID", "USER_ID"),
        help="Resolve only this pending grant after confirming the promotion has settled",
    )
    args = parser.parse_args(argv)
    if args.apply != bool(args.state) or (
        not args.apply
        and (
            args.allow_temporary_editor
            or args.adopt_album
            or args.retry_pending_album
            or args.confirm_viewer
        )
    ):
        parser.error("--apply and --state are required together for all write options")
    if args.recover_viewer and (
        not args.apply
        or args.album_id
        or args.allow_temporary_editor
        or args.adopt_album
        or args.retry_pending_album
    ):
        parser.error(
            "--recover-viewer requires --apply --state and cannot be combined with album operations"
        )
    try:
        state = args.state.expanduser().absolute() if args.state else None
        if state and recover_pending(state, args.config, args.recover_viewer, args.confirm_viewer):
            if args.confirm_viewer or args.recover_viewer:
                return 0
        users = accounts(args.config.expanduser(), state)
        selection = set(args.album_id) if args.album_id else None
        plan = preview(users, args.show_mappings, selection)
        if plan is None:
            return 1
        if state is not None:
            apply_shared(
                users,
                plan,
                state,
                args.allow_temporary_editor,
                args.adopt_album,
                args.retry_pending_album,
                confirm_viewer=args.confirm_viewer,
                selection=selection,
                quiet=args.quiet,
            )
        return 0
    except (
        ValueError,
        OSError,
        HTTPException,
        KeyError,
        TypeError,
        AttributeError,
        ConfigError,
        ValidationError,
    ) as error:
        print(f"Shared restore failed: {error}", file=sys.stderr)
        return 1
