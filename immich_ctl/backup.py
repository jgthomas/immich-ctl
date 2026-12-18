"""Back up Immich originals and snapshots, or verify the last successful backup offline."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from immich_ctl import restore, snapshot
from immich_ctl.config import ConfigError, load_config
from immich_ctl.folder_validate import Client, ValidationError


@dataclass(frozen=True)
class Account:
    name: str
    config: Path
    directory: Path
    owner: str


@dataclass(frozen=True)
class Backup:
    root: Path
    filesystem_uuid: str
    minimum_free_gib: int
    accounts: list[Account]


def component(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", value):
        raise ValueError("Expected a simple account label or directory name.")
    return value


def read_settings(path: Path, selected: str | None) -> Backup:
    with path.open("rb") as stream:
        data = tomllib.load(stream)
    settings = data["backup"]
    root = Path(settings["root"])
    minimum = settings.get("minimum_free_gib", 20)
    if not root.is_absolute() or root == root.parent or root.resolve() != root:
        raise ValueError("Use an absolute backup root without symlinks or '..'.")
    if type(minimum) is not int or minimum < 1:
        raise ValueError("minimum_free_gib must be a positive integer.")
    accounts: list[Account] = []
    for name, entry in data["accounts"].items():
        directory = root / component(entry["directory"])
        config = path.parent / Path(entry["config"]).expanduser()
        owner = str(UUID(str(entry["user_id"])))
        if any(a.directory == directory or a.owner == owner for a in accounts):
            raise ValueError("Each account needs a distinct directory and user ID.")
        accounts.append(Account(component(name), config, directory, owner))
    if selected is not None:
        accounts = [a for a in accounts if a.name == selected]
    if not accounts:
        raise ValueError("No matching backup accounts.")
    return Backup(root, str(UUID(str(settings["filesystem_uuid"]))), minimum, accounts)


def check_storage(job: Backup, *, space: bool = True) -> None:
    mount = job.root.parent
    result = subprocess.run(
        ["findmnt", "--noheadings", "--output", "UUID", "--mountpoint", str(mount)],
        capture_output=True,
        text=True,
    )
    if result.returncode or result.stdout.strip().lower() != job.filesystem_uuid:
        raise ValueError(f"Expected filesystem is not mounted at {mount}.")
    device = mount.stat().st_dev
    if not job.root.is_dir() or job.root.resolve() != job.root or job.root.stat().st_dev != device:
        raise ValueError(f"Expected an existing backup directory on the mounted drive: {job.root}")
    for account in job.accounts:
        base = account.directory
        for path in (base, base / "archive", base / "snapshots", base / "backup-status.json"):
            if path.is_symlink() or (path.exists() and path.stat().st_dev != device):
                raise ValueError(f"Unsafe backup path: {path}")
    if space and shutil.disk_usage(job.root).free < job.minimum_free_gib * 2**30:
        raise ValueError(f"Less than {job.minimum_free_gib} GiB free on backup volume.")


def check_archive_tree(folder: Path, device: int) -> None:
    """Refuse redirects before the exporter can create files under an existing year/month."""
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.is_symlink():
                raise ValueError(f"Unsafe archive symlink: {entry.path}")
            if entry.is_dir(follow_symlinks=False):
                if entry.stat(follow_symlinks=False).st_dev != device:
                    raise ValueError(f"Unexpected filesystem under archive: {entry.path}")
                check_archive_tree(Path(entry.path), device)


def check_coverage(account: Account, wanted: set[str]) -> None:
    """Check ID coverage without reading the contents of every original."""
    plan = restore.RestorePlan(account.owner)
    sidecars = restore.index_sidecars(account.directory / "archive", wanted, plan, quiet=True)
    if plan.problems:
        raise ValidationError(plan.problems[0])
    missing = wanted.copy()
    for identity, paths in sidecars.items():
        for path in paths:
            original = path.with_suffix("")
            if not original.is_symlink() and original.is_file():
                missing.discard(identity)
                break
    if missing:
        raise ValidationError(
            f"Archive missing {len(missing)} of {len(wanted)} active owned originals "
            f"or matching sidecars (example asset {min(missing)}). "
            "Check exporter pagination and asset visibility."
        )
    print(f"{account.name}: {len(wanted)} active owned originals accounted for.")


def read_status(account: Account) -> dict[str, Any]:
    path = account.directory / "backup-status.json"
    if not path.exists():
        if account.directory.exists() and any(account.directory.iterdir()):
            raise ValueError(
                f"Refusing to use a nonempty directory without status: {account.directory}"
            )
        return {
            "schema_version": 1,
            "account_id": account.owner,
            "last_success": None,
            "last_verified": None,
        }
    data = json.loads(path.read_bytes())
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != 1
        or data.get("account_id") != account.owner
    ):
        raise ValueError(f"Unexpected backup status or account in {path}.")
    return data


def save_status(account: Account, status: dict[str, Any]) -> None:
    path = account.directory / "backup-status.json"
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(status, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def now() -> str:
    return datetime.now(UTC).isoformat()


def source(account: Account) -> Client:
    server, key = load_config(account.config)
    client = Client(server, key, 30)
    user = client.read("/users/me")
    if not isinstance(user, dict) or user.get("id") != account.owner:
        raise ValidationError("Source user ID differs from the configured account.")
    return client


def take_snapshot(account: Account, client: Client) -> tuple[str, set[str]]:
    folder = account.directory / "snapshots"
    folder.mkdir(mode=0o700, exist_ok=True)
    snapshot.check_output_directory(folder)
    started = datetime.now(UTC)
    data = snapshot.snapshot(client, started)
    if data["account_id"] != account.owner:
        raise ValidationError("Snapshot belongs to a different account.")
    path = snapshot.write_snapshot(folder, started, data)
    wanted = {
        row["id"]
        for row in data["assets"]
        if row["owner_id"] == account.owner and not row["is_trashed"]
    }
    return str(path.relative_to(account.directory)), wanted


def archive(account: Account, client: Client, args: argparse.Namespace, lock: int) -> None:
    folder = account.directory / "archive"
    if folder.exists():
        check_archive_tree(folder, account.directory.stat().st_dev)
    command = ["immich-archiver", "--dir", str(folder)]
    if args.dry_run:
        command.append("--dry-run")
    else:
        folder.mkdir(mode=0o700, exist_ok=True)
    if args.refresh_sidecars:
        command.append("--refresh-sidecars")
    # Only the archiver child receives credentials. Keep the lock if its parent exits.
    env = dict(os.environ, IMMICH_URL=client.server, IMMICH_API_KEY=client.key)
    print(f"{account.name}: running immich-archiver", flush=True)
    with subprocess.Popen(
        command,
        env=env,
        pass_fds=(lock,),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    ) as child:
        assert child.stdout is not None
        for line in child.stdout:
            # The archiver emits a carriage-return progress line per asset.
            if line.startswith("downloaded ") and not sys.stdout.isatty():
                continue
            print(
                line.rstrip().replace(client.key, "[REDACTED]"),
                end="\r" if line.startswith("downloaded ") else "\n",
                flush=True,
            )
    if child.returncode:
        raise ValidationError(f"immich-archiver exited with status {child.returncode}.")


def verify(account: Account, status: dict[str, Any]) -> None:
    success = status.get("last_success")
    if not isinstance(success, dict):
        raise ValueError("No successful backup recorded.")
    relative = success.get("snapshot")
    if not isinstance(relative, str) or not re.fullmatch(
        r"snapshots/immich-snapshot-[\d.TZ]+\.json", relative
    ):
        raise ValueError("No valid last successful snapshot recorded.")
    path = account.directory / relative
    if path.is_symlink():
        raise ValueError("Refusing a symlinked snapshot.")
    plan = restore.build_plan(account.directory / "archive", path, quiet=False)
    if plan.account_id != account.owner:
        raise ValueError("Snapshot belongs to another account.")
    if plan.snapshot_digest != success.get("sha256"):
        raise ValueError("Saved snapshot contents have changed.")
    if plan.problems:
        raise ValueError(f"{len(plan.problems)} restore problems. First: {plan.problems[0]}")
    print(
        f"{account.name}: {len(plan.uploads)} originals verified, {len(plan.deferred)} deferred relationships."
    )
    status["last_verified"] = {"snapshot": relative, "completed_at": now()}


def run(job: Backup, args: argparse.Namespace, lock: int) -> int:
    statuses = {a: read_status(a) for a in job.accounts}
    pending: dict[Account, tuple[Client, str, set[str]]] = {}
    failed: set[Account] = set()
    if not args.verify_only:
        if not shutil.which("immich-archiver"):
            raise ValueError("immich-archiver is missing from PATH.")
        for account, status in statuses.items():
            check_storage(job)
            status["last_attempt"] = {"started_at": now(), "status": "snapshot"}
            try:
                client = source(account)
                relative = ""
                wanted: set[str] = set()
                if not args.dry_run:
                    account.directory.mkdir(mode=0o700, exist_ok=True)
                    save_status(account, status)
                    print(f"{account.name}: taking snapshot", flush=True)
                    relative, wanted = take_snapshot(account, client)
                    with (account.directory / relative).open("rb") as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    status["last_attempt"].update(
                        status="awaiting_archive", snapshot=relative, sha256=digest
                    )
                    save_status(account, status)
                pending[account] = client, relative, wanted
            except (ConfigError, ValidationError, ValueError) as error:
                failed.add(account)
                print(f"{account.name}: {error}", file=sys.stderr)
                if not args.dry_run and (account.directory / "backup-status.json").exists():
                    status["last_attempt"].update(status="snapshot_failed", finished_at=now())
                    save_status(account, status)

    for account, (client, relative, wanted) in pending.items():
        check_storage(job)
        status = statuses[account]
        if not args.dry_run:
            status["last_attempt"]["status"] = "archiving"
            save_status(account, status)
        try:
            archive(account, client, args, lock)
            if not args.dry_run:
                check_coverage(account, wanted)
        except ValidationError as error:
            failed.add(account)
            print(f"{account.name}: {error}", file=sys.stderr)
        if not args.dry_run:
            check_storage(job, space=False)
            result = "archive_failed" if account in failed else "success"
            status["last_attempt"].update(status=result, finished_at=now())
            if account not in failed:
                print(f"{account.name}: archived against {relative}")
                status["last_success"] = {
                    "snapshot": relative,
                    "sha256": status["last_attempt"]["sha256"],
                    "completed_at": now(),
                }
            save_status(account, status)

    if args.verify or args.verify_only:
        for account, status in statuses.items():
            if account in failed:
                continue
            check_storage(job, space=False)
            try:
                verify(account, status)
                result = "success"
            except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
                failed.add(account)
                print(f"{account.name}: verification failed: {error}", file=sys.stderr)
                result = "failed"
            if (
                isinstance(status.get("last_success"), dict)
                and "snapshot" in status["last_success"]
            ):
                status["last_verification_attempt"] = {
                    "status": result,
                    "finished_at": now(),
                    "snapshot": status["last_success"]["snapshot"],
                }
                save_status(account, status)
    print(f"{len(statuses) - len(failed)}/{len(statuses)} accounts succeeded.")
    return int(bool(failed))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, metavar="TOML")
    parser.add_argument("--account", help="Only process this configured account label")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--dry-run",
        action="store_true",
        help="Check identities and preview downloads without writing",
    )
    modes.add_argument(
        "--verify", action="store_true", help="Verify successful archives after download"
    )
    modes.add_argument(
        "--verify-only", action="store_true", help="Verify the last successful snapshots offline"
    )
    parser.add_argument(
        "--refresh-sidecars",
        action="store_true",
        help="Rewrite existing JSON sidecars during archiving",
    )
    args = parser.parse_args(argv)
    if args.refresh_sidecars and args.verify_only:
        parser.error("--refresh-sidecars requires an archive run")
    try:
        job = read_settings(args.config.expanduser(), args.account)
        check_storage(job, space=not args.verify_only)
        lock = os.open(job.root, os.O_DIRECTORY | os.O_RDONLY)
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Another backup or verification is running.") from None
            return run(job, args, lock)
        finally:
            os.close(lock)
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        print(f"Backup stopped: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
