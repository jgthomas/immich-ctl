"""Offline shared album reconciliation from completed individual restores."""

import argparse
import fcntl
import hashlib
import json
import sqlite3
import sys
import tomllib
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from immich_ctl.album import asset_id
from immich_ctl.restore import by_id
from immich_ctl.restore_apply import completion_digest, mapped_ids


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


@dataclass
class Album:
    title: str
    description: str | None
    owner: str
    roles: dict[str, str]
    members: set[str]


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
        assets = {asset_id(k): asset_id(v) for k, v in mapped_ids(db, "asset").items() if v}
        albums = {asset_id(k): asset_id(v) for k, v in mapped_ids(db, "album").items() if v}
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
    )


def accounts(config: Path) -> dict[str, Account]:
    with config.open("rb") as stream:
        entries = tomllib.load(stream)["accounts"]
    if not isinstance(entries, dict) or len(entries) < 2:
        raise ValueError("Supply at least two restored accounts.")
    result: dict[str, Account] = {}
    for label, entry in entries.items():
        if not isinstance(entry, dict) or set(entry) != {"snapshot", "state"}:
            raise ValueError(f"{label}: expected snapshot and state paths only.")
        try:
            user = read_account(
                label, config.parent / entry["snapshot"], config.parent / entry["state"]
            )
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
    return Album(title, description, owner, roles, {asset_id(i) for i in row["asset_ids"]})


def preview(users: dict[str, Account], show_mappings: bool) -> int:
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

    blocked = created = reused = 0
    for identity, album in sorted(records.items()):
        owner = users.get(album.owner)
        foreign = {m for m in album.members if owners.get(m) != album.owner}
        if len(album.roles) == 1 and not foreign:
            continue
        print(f"Album {album.title!r} ({identity})")
        problems = []
        for participant in sorted(album.roles):
            if participant not in users:
                problems.append(f"missing account {participant}")
            elif identity not in users[participant].snapshots:
                problems.append(f"missing album in {users[participant].label}")
        contributions: dict[str, list[tuple[str, str]]] = {}
        for member in sorted(album.members):
            contributor = owners.get(member)
            if contributor is None or contributor not in album.roles:
                problems.append(f"unknown or non-participant owner for {member}")
            elif contributor in users:
                target = users[contributor].assets.get(member)
                if target is None:
                    problems.append(f"unavailable or trashed asset {member}")
                else:
                    contributions.setdefault(contributor, []).append((member, target))
        existing = owner.albums.get(identity) if owner else None
        if owner and not problems and bool(existing) == bool(foreign):
            problems.append("unexpected individual album mapping")
        if problems:
            blocked += 1
            print("  Blocked: " + ", ".join(problems))
            continue
        assert owner is not None
        if existing:
            reused += 1
            action = f"Reuse {existing}"
        else:
            created += 1
            action = "Create"
        print(f"  {action} as {owner.label} ({len(album.members)} members)")
        for participant, role in sorted(album.roles.items()):
            pairs = contributions.get(participant, [])
            count = len(pairs)
            temporary = " (temporary editor needed)" if role == "viewer" and count else ""
            print(f"  {users[participant].label}: {role}, {count} assets{temporary}")
            if show_mappings:
                for source, destination in pairs:
                    print(f"    {source} -> {destination}")
    print(f"Shared albums: {created} to create, {reused} to reuse, {blocked} blocked.")
    return int(blocked > 0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", required=True, type=Path, help="Recovery TOML with snapshot and state paths"
    )
    parser.add_argument(
        "--show-mappings",
        action="store_true",
        help="List source and destination asset IDs by contributor",
    )
    args = parser.parse_args(argv)
    try:
        return preview(accounts(args.config.expanduser()), args.show_mappings)
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        print(f"Cannot preview shared restore: {error}", file=sys.stderr)
        return 1
