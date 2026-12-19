# Backup and snapshots

Follow the [backup runbook](RUNBOOK.md) for initial setup, routine downloads
and verification. This reference covers individual options and status fields.
Use [immich-snapshot](#snapshot-assets-and-album-memberships) on its own
for an inventory without media. For recovery, follow the
[restore runbook](../restore/RUNBOOK.md).

## Back up accounts

Run commands from the repository root on Linux with `findmnt` and stock
`immich-archiver` on PATH. Use the same archiver version for repeat runs
(initial target v0.1.10). The backup command never installs or updates it.

Copy [backup.example.toml](backup.example.toml) to
`~/.config/immich-ctl/backup.toml`. Edit the account sections to match the
[source INIs](../README.md#account-setup). Use the user ID printed by
`./utilities/immich-ping --config /path/to/account.ini` for each account.
Paths to INIs resolve from the TOML directory. Add a third section if needed.
Use a distinct directory and user ID for every account. Only explicitly
listed accounts run. Keep credentials outside the backup.

The configured root must already exist directly under the mount point.
The command checks its filesystem UUID and takes an exclusive lock on the
root directory. Before starting the exporter it rejects symlinks and nested
directories on other filesystems inside the archive. The 20 GiB default
is a minimum free-space check before each download and snapshot. Allow enough additional space for the entire download. The
check cannot reserve space or stop an in-flight download.

```bash
config="$HOME/.config/immich-ctl/backup.toml"
./backup/immich-backup --config "$config" --dry-run
```

Dry run contacts Immich to check identities and invokes the archiver in
preview mode. It skips snapshot collection and writes no backup files.
Add `--account first` to any command to limit it to one configured label.

For the initial monitored backup, follow the downloads with offline verification.

```bash
./backup/immich-backup --config "$config" --verify
```

For routine incremental updates and separate monthly verification, use
these commands independently. Scheduling is separate.

```bash
./backup/immich-backup --config "$config"
./backup/immich-backup --config "$config" --verify-only
```

Use `--refresh-sidecars` manually when needed. It asks the archiver to
rewrite existing sidecars as part of an incremental download. Ordinary
runs leave existing matching pairs alone. Neither mode prunes old media,
sidecars or snapshots. Each account exports its own originals. Shared album
membership comes from the snapshots.

## Logging a manual run

Use `--log-file` to append a private execution log. Create the parent
directory first. For example, to monitor the initial download, run

```bash
mkdir -p "$HOME/.local/state/immich-ctl/logs"
./backup/immich-backup --config "$HOME/.config/immich-ctl/backup.toml" \
  --log-file "$HOME/.local/state/immich-ctl/logs/backup.log"
```

Follow the log in another terminal with
`tail -f "$HOME/.local/state/immich-ctl/logs/backup.log"`. The command creates a new log
with mode `0600`. An existing log must have the same permissions, belong to
you and be a regular file with no other links. Keep logs outside the backup
root and separate from the TOML and INI files.

With logging enabled, the terminal and log show UTC timestamps, account
labels, stage messages, individual download failures and final totals.
The coordinator requests verbose archiver output and summarises successful
activity about once a minute as files complete. A stalled request or large
video can delay the next update. Progress counts describe archiver operations,
which can include multiple encounters with a Live Photo component.
An error can include the filename and server response. Treat logs as
private even though the coordinator redacts the API keys it loads.

Use the same option with `--dry-run`, `--verify` or `--verify-only`.
A logged dry run writes the requested log but leaves the backup unchanged.
Detailed restore verification progress stays on the terminal. Without
`--log-file` the command keeps its usual archiver counters and writes no
execution log.

## Reading the result

All selected snapshots are collected before sequential archiver runs.
Choose a quiet period because source changes can still occur between
requests. After each download the coordinator checks that every active
owned asset in the snapshot has a matching sidecar and original file.
This catches incomplete exports even if the archiver exits successfully,
including missed pages on servers that only return cursor pagination.
A failure preserves the previous successful snapshot reference. The check
reads sidecars but leaves hashing media contents to full verification.

Each account directory contains the following files.

- `archive/` holds original files and adjacent JSON sidecars.
- `snapshots/` holds timestamped inventories, including any taken before
  a failed download.
- `backup-status.json` records the source user ID, latest attempt, last
  successful download and last successful verification. Each update
  replaces the status file atomically.

Use `last_success.snapshot` relative to the account directory to locate the
latest completed export. Check `last_verification_attempt` for failures and
`last_verified.snapshot` for the last passing inventory. A successful
download alone does not establish integrity. A failed verification leaves
the previous verification record intact. All snapshots share one evolving
archive, so an older record cannot guarantee that the files are unchanged.

Verification uses the individual restore preview to check active owned
originals, their checksums, sidecars and relationships against the recorded
snapshot. It also checks the snapshot's SHA-256 digest. Deferred relationships
such as mixed-owner albums still need the shared recovery step.
`--verify-only` requires no credentials, server or archiver. It writes its
result to the status file, so the volume must be writable.

Exit status 0 means all selected operations succeeded. A source or exporter
failure skips the affected account and returns a nonzero status after the
remaining accounts run. Storage and configuration errors can stop the whole
run. After an interruption, check the drive and rerun the same command.
A nonempty account directory without a matching status file requires
investigation before reuse. Keep the existing archive and snapshots intact.

## Snapshot assets and album memberships

Record the account's asset inventory and album memberships so you can compare
changes after phone sync or rebuild relationships from a backup.

```bash
./backup/immich-snapshot --config "$config" --output-dir /path/to/snapshots
```

Use an existing writable directory on a filesystem that supports hard links
for atomic publication. The command checks this before contacting Immich
and prints the path to a new UTC-timestamped JSON file. It uses the
cursor-based metadata search introduced in Immich 3.2 and downloads no media.

### What the snapshot records

**Assets.** The manifest records asset IDs and server-reported SHA-1 checksums
as lowercase hex. It includes owned assets without albums and covers timeline,
archived, hidden and trashed assets visible to the API key. Each asset records
its Immich filename and capture timestamp as `original_filename` and
`file_created_at`. The `live_photo_video_id` field links a still to its motion
asset. The `is_favorite` field is null when Immich does not report it or when
another user owns the asset, because Immich masks their favorite state.

**Albums and stacks.** Each accessible album is recorded by ID with its member
asset IDs, description and cover asset ID. This includes empty albums, shared
albums and separate albums with the same name. The `users` entries preserve
user IDs and roles, including the owner, when Immich provides them. The
`stacks` list records the configured account’s stack IDs, member asset IDs and
primary asset IDs.

**Unavailable fields and checksums.** Unavailable fields are recorded as null.
Shared album members whose checksums are withheld retain their asset IDs with
`checksum: null`. The `checksum_kind` field distinguishes content hashes,
external-library hashes, unverified hashes and unavailable hashes. Immich can
derive external-library hashes from file paths.

**Snapshot scope and timing.** Locked assets require elevated access outside
this API-key workflow. Take snapshots while uploads and album edits are idle,
since the command can only retry when it detects an inconsistency.

### When to take a snapshot

**Phone-sync reconciliation.** After completing a bulk import, such as a
Google Photos Takeout migration, take a baseline snapshot before enabling
phone sync. Take a second snapshot after sync settles. Compare asset IDs,
checksums and album memberships to identify new uploads, byte-identical
duplicates and membership changes.

**Backup and restore.** Store a fresh snapshot alongside each
`immich-archiver` backup. The archive sidecars carry the source asset IDs. After
re-uploading the archive, match checksums marked `content` to the destination
asset IDs before rebuilding the albums from the manifest. Other checksum kinds
need independent file verification. Check archive coverage before a
restore, especially for shared and trashed assets. Restoring access requires
mapping the recorded user IDs to destination accounts. Public sharing links
are outside the snapshot's scope. Live Photo links, album covers, and stack
members refer to source asset IDs. Those IDs remain in the manifest even
if the referenced assets fall outside the snapshot scope. See the
[restore reference](../restore/README.md) for the relationships it can recreate.

## Testing before an upgrade

Run [the backup E2E suite](../tests/e2e/README.md#backup-orchestration-make-test-e2e-backup)
with `make test-e2e-backup`. It uses disposable local Immich accounts.
Immich v3.4.2 and stock immich-archiver v0.1.10 passed the 1,001-original
test. The server returned `nextPage` for the archiver's page-based request
and supported cursor-based requests from the snapshot command. Repeat the
test when changing versions. An export that stops at 1,000 assets on a
larger account warrants checking pagination before relying on that backup.
