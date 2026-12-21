"""Preview or apply a restore of one Immich account backup."""

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from immich_ctl.album import asset_id
from immich_ctl.asset_upload import Upload
from immich_ctl.config import ConfigError
from immich_ctl.folder_validate import ValidationError
from immich_ctl.restore_apply import apply_restore, upload_from_backup
from immich_ctl.restore_progress import Progress
from immich_ctl.restore_relationships import active_album, album_cover, plan_stacks


@dataclass
class RestorePlan:
    account_id: str
    snapshot_digest: str | None = None
    uploads: dict[str, Upload] = field(default_factory=dict)
    albums: dict[str, tuple[str, list[str]]] = field(default_factory=dict)
    notices: list[str] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    unused_sidecars: int = 0
    motion_ids: dict[str, str] = field(default_factory=dict)
    covers: dict[str, str] = field(default_factory=dict)
    stacks: dict[str, list[str]] = field(default_factory=dict)
    descriptions: dict[str, str | None] = field(default_factory=dict)

    @property
    def originals(self) -> dict[str, Path]:
        return {identity: upload.path for identity, upload in self.uploads.items()}


def load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}.")
    return value


def by_id(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    indexed = {}
    for row in rows:
        identity = asset_id(row["id"])
        if identity in indexed:
            raise ValueError(f"Snapshot repeats ID {identity}.")
        indexed[identity] = row
    return indexed


def index_sidecars(
    archive: Path, wanted: set[str], plan: RestorePlan, quiet: bool
) -> dict[str, list[Path]]:
    sidecars: dict[str, list[Path]] = {}
    paths = sorted(archive.rglob("*.json"))
    progress = Progress("Indexing sidecars", quiet, len(paths))
    for path in progress.track(paths):
        if path.is_symlink() or not path.is_file():
            plan.problems.append(f"Invalid sidecar path: {path.relative_to(archive)}.")
            continue
        try:
            sidecar = load_json(path)
            identity = asset_id(sidecar["id"])
        except (KeyError, OSError, ValueError) as error:
            plan.problems.append(f"Invalid sidecar {path.relative_to(archive)}: {error}")
            continue
        if identity not in wanted:
            plan.unused_sidecars += 1
        elif sidecar.get("ownerId") != plan.account_id:
            plan.problems.append(f"Sidecar owner mismatch for {identity}.")
        else:
            sidecars.setdefault(identity, []).append(path)
    return sidecars


def original_problem(archive: Path, path: Path, identity: str, checksum: str) -> str | None:
    relative = path.relative_to(archive)
    if path.is_symlink() or not path.is_file():
        return f"Missing or invalid original for {identity}: {relative}."
    try:
        with path.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha1").hexdigest()
    except OSError as error:
        return f"Cannot read original for {identity}: {error}"
    if actual != checksum:
        return f"Checksum mismatch for {identity}: {relative}."
    return None


def check_originals(
    archive: Path,
    assets: dict[str, dict[str, Any]],
    wanted: set[str],
    plan: RestorePlan,
    quiet: bool,
) -> None:
    sidecars = index_sidecars(archive, wanted, plan, quiet)
    checksums: dict[str, str] = {}
    progress = Progress("Checking archive originals", quiet, len(wanted))
    for identity in progress.track(sorted(wanted)):
        if identity not in sidecars:
            plan.problems.append(f"Missing usable sidecar for {identity}.")
            continue
        asset = assets[identity]
        checksum = asset.get("checksum")
        if (
            asset.get("checksum_kind") != "content"
            or not isinstance(checksum, str)
            or re.fullmatch(r"[0-9a-f]{40}", checksum) is None
        ):
            plan.problems.append(f"No verified content checksum in snapshot for {identity}.")
            continue
        # A motion asset shared by several stills can have several archive paths.
        failures = []
        for sidecar in sidecars[identity]:
            original = sidecar.with_suffix("")
            problem = original_problem(archive, original, identity, checksum)
            if problem is not None:
                failures.append(problem)
                continue
            try:
                plan.uploads[identity] = upload_from_backup(
                    original, checksum, asset, identity, plan.account_id
                )
            except (OSError, ValueError) as error:
                failures.append(f"{sidecar.relative_to(archive)}: {error}")
                continue
            break
        else:
            plan.problems.extend(failures)
            continue
        if checksum in checksums:
            plan.problems.append(f"Identical content for {checksums[checksum]} and {identity}.")
        checksums.setdefault(checksum, identity)


def build_plan(
    archive: Path, snapshot: Path, selection: set[str] | None = None, *, quiet: bool = True
) -> RestorePlan:
    if not archive.is_dir():
        raise ValueError(f"Archive directory does not exist: {archive}.")
    raw = snapshot.read_bytes()
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Expected a snapshot object.")
    digest = hashlib.sha256(raw).hexdigest() if selection is None else None
    del raw
    if (
        type(data.get("schema_version")) is not int
        or data["schema_version"] != 1
        or data.get("checksum_algorithm") != "sha1"
    ):
        raise ValueError("Expected a schema version 1 immich-snapshot with SHA-1 checksums.")
    owner = asset_id(data["account_id"])
    assets = by_id(data["assets"])
    owners = {identity: asset_id(row["owner_id"]) for identity, row in assets.items()}
    trashed = set()
    for identity, row in assets.items():
        flag = row.get("is_trashed")
        if type(flag) is not bool:
            raise ValueError(f"Snapshot asset {identity} must have a boolean is_trashed flag.")
        if flag:
            trashed.add(identity)
    owned = {
        identity for identity, user in owners.items() if user == owner and identity not in trashed
    }
    if selection is not None and (not selection or selection - owned):
        raise ValueError(
            "Selection must contain only active asset IDs owned by the snapshot account."
        )
    wanted = set(owned if selection is None else selection)
    motion_ids = {}
    for identity in sorted(wanted):
        motion = assets[identity].get("live_photo_video_id")
        if motion is not None:
            motion = asset_id(motion)
            if motion not in owned:
                raise ValueError(f"Missing owned Live Photo motion asset {motion} for {identity}.")
            if assets[motion].get("visibility") == "timeline":
                raise ValueError(
                    f"Cannot restore Live Photo {identity} with timeline-visible motion asset {motion}. "
                    "Immich hides the motion asset when it links the pair."
                )
            wanted.add(motion)
            motion_ids[identity] = motion

    for still, motion in motion_ids.items():
        if still == motion or motion in motion_ids:
            raise ValueError(f"Invalid Live Photo dependency for {still}.")

    plan = RestorePlan(owner, snapshot_digest=digest, motion_ids=motion_ids)
    check_originals(archive, assets, wanted, plan, quiet)
    available = {
        identity
        for identity in plan.uploads
        if identity not in motion_ids or motion_ids[identity] in plan.uploads
    }
    plan.stacks = plan_stacks(
        by_id(data.get("stacks", [])),
        {i for i, user in owners.items() if user == owner},
        wanted,
        selection is not None,
        plan.deferred,
    )
    for identity, album in by_id(data["albums"]).items():
        label = f"{album['name']!r} ({identity})"
        album_owners = [
            asset_id(user["user_id"]) for user in (album["users"] or []) if user["role"] == "owner"
        ]
        if len(album_owners) != 1:
            plan.problems.append(f"Album {label} does not identify exactly one owner.")
            continue
        if album_owners[0] != owner:
            continue
        members = list(dict.fromkeys(asset_id(member) for member in album["asset_ids"]))
        if selection is not None and not (wanted & set(members)):
            continue
        dependencies = []
        blocked = []
        omitted = []
        members, cover, notice = active_album(members, album_cover(album, set(members)), trashed)
        if notice:
            plan.notices.append(f"Album {label}: {notice}")
        for member in members:
            if member in available:
                continue
            member_owner = owners.get(member)
            if member_owner is not None and member_owner != owner:
                dependencies.append(f"{member} from account {member_owner}")
            elif member not in wanted and member in owned:
                omitted.append(member)
            else:
                blocked.append(member)
        if blocked:
            plan.problems.append(f"Album {label} has unavailable members: {', '.join(blocked)}.")
        if dependencies:
            plan.deferred.append(f"Album {label} needs {', '.join(dependencies)}.")
        if omitted:
            plan.deferred.append(f"Album {label} has {len(omitted)} members outside the selection.")
        if not (blocked or dependencies or omitted):
            name, description = album["name"], album.get("description")
            if not isinstance(name, str) or not name.strip():
                plan.problems.append(f"Invalid album name for {identity}.")
                continue
            if description is not None and not isinstance(description, str):
                plan.problems.append(f"Invalid album description for {identity}.")
                continue
            plan.albums[identity] = (name, members)
            plan.descriptions[identity] = description
            if cover:
                plan.covers[identity] = cover
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quiet", action="store_true", help="Hide periodic progress on stderr")
    parser.add_argument("--archive", required=True, type=Path, metavar="DIRECTORY")
    parser.add_argument("--snapshot", required=True, type=Path, metavar="JSON")
    parser.add_argument(
        "--asset-ids-file", type=Path, metavar="FILE", help="Plan a subset of the account"
    )
    parser.add_argument(
        "--apply", action="store_true", help="Write to the destination Immich account"
    )
    parser.add_argument(
        "--config", type=Path, metavar="INI", help="Destination credentials for --apply"
    )
    parser.add_argument("--state", type=Path, metavar="FILE", help="SQLite resume file for --apply")
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument(
        "--adopt-album",
        type=asset_id,
        metavar="DESTINATION_ID",
        help="Verify and save the destination ID for a pending album creation",
    )
    recovery.add_argument(
        "--retry-pending-album",
        type=asset_id,
        metavar="SOURCE_ID",
        help="Retry a pending creation after confirming it did not create an album",
    )
    args = parser.parse_args(argv)
    if args.apply and (args.config is None or args.state is None):
        parser.error("--apply requires --config and --state")
    if not args.apply and any(
        value is not None
        for value in (args.config, args.state, args.adopt_album, args.retry_pending_album)
    ):
        parser.error("Destination options require --apply")
    try:
        selection = (
            {asset_id(line) for line in args.asset_ids_file.expanduser().read_text().split()}
            if args.asset_ids_file is not None
            else None
        )
        plan = build_plan(
            args.archive.expanduser(), args.snapshot.expanduser(), selection, quiet=args.quiet
        )
    except (OSError, KeyError, TypeError, AttributeError, ValueError) as error:
        print(f"Cannot plan restore: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print(f"Account {plan.account_id}: {len(plan.uploads)} checksum-verified originals.")
    print(f"{len(plan.albums)} complete owned albums.")
    for identity, (name, members) in plan.albums.items():
        print(f"  {name!r} ({identity}): {len(members)} members")
    print(f"{len(plan.covers)} saved album covers and {len(plan.stacks)} complete asset stacks.")
    if plan.unused_sidecars:
        print(f"{plan.unused_sidecars} sidecars outside the restore scope.")
    for notice in plan.notices:
        print(f"Note: {notice}")
    for deferred in plan.deferred:
        print(f"Deferred: {deferred}")
    for problem in plan.problems:
        print(f"Error: {problem}", file=sys.stderr)
    if plan.problems or not args.apply:
        return int(bool(plan.problems))
    try:
        archive = args.archive.expanduser().resolve()
        state = args.state.expanduser().absolute()
        inputs = (args.config, args.snapshot, args.asset_ids_file)
        if state.resolve().is_relative_to(archive) or any(
            state.resolve() == path.expanduser().resolve() for path in inputs if path is not None
        ):
            raise ValueError(
                "Restore state must be outside the archive and separate from input files."
            )
        apply_restore(
            plan,
            args.config.expanduser(),
            state,
            args.adopt_album,
            args.retry_pending_album,
            quiet=args.quiet,
        )
    except (ConfigError, ValidationError, OSError, ValueError) as error:
        print(f"Restore stopped: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0
