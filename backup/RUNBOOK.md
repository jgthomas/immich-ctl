# Immich backup runbook

Use this to maintain a local copy of each account’s originals, sidecars and
dated snapshots. The source account is read-only. Run one command for all
configured accounts so their snapshots are taken close together.

For routine use, [set the paths](#1-set-the-paths) and go to
[nightly backup](#4-run-the-nightly-backup) or
[monthly verification](#5-verify-the-latest-successful-backup).
For a failed run, see [handling failures](#7-handle-a-failed-or-interrupted-run).

## 1. Set the paths

Run the Bash examples from the repository root as the desktop user.
Keep the same shell open for the following steps.

```bash
config="$HOME/.config/immich-ctl/backup.toml"
log="$HOME/.local/state/immich-ctl/logs/backup.log"
mkdir -p "$(dirname "$log")"
```

Keep the log private. It can contain filenames and server errors. The command
creates it with mode `0600` and appends on subsequent runs. Log times are UTC.

## 2. Prepare the accounts and storage once

1. Check the [requirements](../README.md#requirements). Confirm that
   `findmnt` and stock `immich-archiver` are on PATH. The archiver can report
   `dev` for a Go installation. If Go is available, inspect the module version
   with `go version -m "$(command -v immich-archiver)"`.
2. Create a [private INI](../README.md#account-setup) for each source user.
   Check each account’s identity with `./utilities/immich-ping --config PATH`.
   Keep test accounts out of the backup configuration.
3. For a new installation, use [backup.example.toml](backup.example.toml)
   as the template for `$config`. Give each account a unique label, user UUID
   and directory. Relative INI paths start at the TOML directory. Keep API
   keys in the INIs. Leave an existing working configuration in place.
4. Mount the SSD and confirm its mount point, UUID and free space. Set
   `mount` below to the **parent** of the configured backup root.

```bash
mount="/run/media/$USER/REPLACE_WITH_FILESYSTEM_UUID"
findmnt --mountpoint "$mount" --output TARGET,UUID,FSTYPE,AVAIL
```

Check the UUID against `filesystem_uuid` before creating the backup root.
If the mount is absent or incorrect, stop. On first use, create the configured
root directory directly on the mounted drive and restrict access to your user.
Allow space for the entire download plus the configured reserve. The default
20 GiB threshold is checked before each snapshot and download.

## 3. Preview and make the initial backup

Choose a quiet period. Pause bulk imports and avoid album edits during the
snapshots. Preview the accounts and planned downloads.

```bash
./backup/immich-backup --config "$config" --dry-run --log-file "$log"
```

Check the expected accounts and failures before continuing. A dry run reads
the source and writes only the requested log. It skips snapshot collection.
Live Photo motion videos can appear twice in the preview.

Start the full download with the [nightly command](#4-run-the-nightly-backup).
Allow it to finish before closing the terminal or disconnecting the SSD.
On success, [verify the backup](#5-verify-the-latest-successful-backup) immediately.
Run the nightly command again after normal library activity to confirm it reuses
existing files and captures new assets.

## 4. Run the nightly backup

Check the SSD is mounted. Use the same command for the initial download,
incremental updates and retries.

```bash
./backup/immich-backup --config "$config" --log-file "$log"
```

The command collects all selected snapshots first, then downloads one
account at a time. Check for a zero exit status and a final summary showing
all configured accounts succeeded. To follow progress in a second terminal,
run

```bash
tail -f "$HOME/.local/state/immich-ctl/logs/backup.log"
```

- **Downloaded** counts files written. **Skipped** means the archiver found
  a file and a matching sidecar ID. This is expected on later runs and for
  repeated Live Photo components even during the first run.
- **Coverage** checks that each active owned source ID has a matching
  sidecar and original. Full verification checks the actual bytes.
- **Failed** requires investigation. Other accounts may still succeed.

Keep all dated snapshots and existing originals. A photo moved to trash
can remain on disk while dropping out of the active restore set.
Use `--refresh-sidecars` only for a deliberate manual metadata refresh.
It rewrites matching sidecars and can also download new files.

## 5. Verify the latest successful backup

Run after the first download, monthly and after significant migrations or
exporter upgrades. Wait for any active backup to finish.

```bash
./backup/immich-backup --config "$config" --verify-only --log-file "$log"
```

This works with the source offline. The SSD must be writable for status
updates. Each account uses its latest successful snapshot, even if a more
recent download failed. Check the verified original count, investigate errors
and review deferred relationships. Mixed-owner albums may require the
[shared recovery step](../restore/RUNBOOK.md#4-reconcile-shared-albums).

Verification covers active owned originals in the selected snapshot. It does
not test every historical file, video playback or a live restore.

## 6. Check the recovery point

Under the configured root, inspect each account’s `backup-status.json`.
Compare the following fields with the [execution log](README.md#logging-a-manual-run).

| Field | What to check |
| --- | --- |
| `last_attempt` | Did the latest download finish successfully? |
| `last_success.snapshot` | Which snapshot belongs to the last completed download? |
| `last_verification_attempt` | Did the last offline check pass, and which snapshot did it check? |
| `last_verified.snapshot` | Which snapshot most recently passed full verification? |

Snapshot paths are relative to the account directory. After a nightly backup,
the last verified snapshot will usually be older than the last successful one.
To verify the latest recovery point, repeat step 5. Keep the `archive/` tree
and the corresponding `snapshots/` files together. All snapshots refer to the
same evolving archive. For a recovery rehearsal, follow the
[restore runbook](../restore/RUNBOOK.md).

## 7. Handle a failed or interrupted run

Read the log from the latest start time. Check each account’s status before
retrying. The command can stop before opening the log, so also check terminal
output or the scheduler’s journal.

| Finding | Action |
| --- | --- |
| Missing mount, wrong UUID or low space | Check the drive and available capacity. Never create a substitute directory on the desktop filesystem. |
| Another run holds the lock | Wait for it to finish. Check progress before assuming it has stalled. |
| Identity or authentication failure | Check the INI and expected user UUID with `immich-ping`. Preserve the existing account directory. |
| Network interruption or failed download | Resolve the cause and rerun step 4. Existing matching pairs are reused. |
| Missing originals or sidecars | Check the account, exporter version and [pagination behaviour](README.md#testing-before-an-upgrade). Retry after the source settles. |
| Checksum mismatch | Preserve the affected files and snapshot. Investigate against another trusted copy. Incremental downloads can skip damaged originals with matching IDs. |
| Missing or inconsistent status file | Stop and investigate the path and account association. Keep all archive data and earlier snapshots. |

For a single-account retry, append `--account first` to the relevant command,
substituting the configured label. Repeat verification after fixing a failure.
If shared albums changed during the interruption, run all accounts together
again to capture closely timed snapshots.

## Scheduling

The intended cadence is nightly downloads and monthly offline verification.
Desktop scheduling, notifications and off-site copies are managed separately.
The commands above can be run manually without systemd.
