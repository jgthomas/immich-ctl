# Immich recovery runbook

Use this to rebuild a fresh Immich installation from local originals, sidecars
and account snapshots. The source server can stay offline throughout. **Never point
an apply command at the source server.**

If a restore already started, go to [Interrupted recovery](#interrupted-recovery)
before running anything. Keep the existing journals.

## 1. Choose the recovery point

Use a readable local copy of the backup. Keep it read-only if possible.
For each account, identify the matching archive and snapshot from the same
backup run. Keep each original beside its archiver JSON sidecar. Keep snapshot
JSON outside the archive tree. Check free space for originals, generated
media and the destination database.

The examples use two accounts. For a third, repeat the individual steps for
`third` and add a matching TOML section. For one account, skip step 4 and
record any shared albums still deferred.

Run the Bash examples from the repository root with Python 3.11+.
Adapt the paths to the recovered files. The examples assume sibling
directories named `backup` and `work` under the same root. Choose a fresh,
private, persistent work directory for each new destination.

```bash
umask 077
root="$HOME/immich-recovery"
backup="$root/backup"
work="$root/work"
mkdir -p "$work/first" "$work/second"
```

| Account | Read from backup | Create under work |
| --- | --- | --- |
| first | `first/archive/`, `first/snapshot.json` | `first/destination.ini`, `first/restore.sqlite` |
| second | `second/archive/`, `second/snapshot.json` | `second/destination.ini`, `second/restore.sqlite` |

Let the restore commands create the SQLite files. Never pre-create empty
journals. If the actual snapshots have dated names, use their exact paths
in both the commands and TOML.

## 2. Preview every account offline

Define this helper in the same shell. Without `--apply` it only reads local
files. Stop on any failed command before moving on to the next step.

```bash
restore_account() {
    local account="$1"
    shift
    ./restore/immich-restore --archive "$backup/$account/archive" \
        --snapshot "$backup/$account/snapshot.json" "$@"
}

restore_account first
restore_account second
```

Check the expected number of active owned assets for each account. Investigate
missing originals, bad checksums or unusable metadata against the preserved
backup. A successful preview checks the supplied snapshot's inventory.
It cannot detect photos missing from both the snapshot and the archive.

Record deferred albums and stacks. Mixed-owner albums normally wait for
step 4. Trashed members are excluded while the remaining album is restored,
even if empty. Immich can choose a replacement for a trashed cover. A stack
with a trashed member stays deferred. Use a full restore for each account.
A subset cannot supply the completion record needed for shared recovery.

## 3. Restore one account at a time

Prepare a clean destination with a distinct user for each source account.
Keep phone uploads, other imports and manual edits paused until verification.
Create a destination API key as each intended user. Save each key privately
in that user's `destination.ini` under work. This example assumes a local
server on port 2283.

```ini
[immich]
server = http://127.0.0.1:2283
api_key = REPLACE_WITH_DESTINATION_KEY
```

Check the URL and account identity for each key. A successful connection
alone cannot tell you whether you paired the archives correctly.

```bash
./utilities/immich-ping --config "$work/first/destination.ini"
./utilities/immich-ping --config "$work/second/destination.ini"
```

Define the apply helper. Run each account separately and check its exit
status and summary before continuing. A long video can pause progress output.

```bash
apply_account() {
    local account="$1"
    shift
    restore_account "$account" --apply --config "$work/$account/destination.ini" \
        --state "$work/$account/restore.sqlite" "$@"
}

apply_account first
apply_account second
```

Repeat each successful apply with the same journal before sharing.
Expect zero new uploads and successful verification of the mapped originals,
complete stacks, owned albums and saved covers. Investigate any unexpected
change. Keep all journals even after success.

## 4. Reconcile shared albums

Save the following as `$work/recovery.toml`. Relative paths resolve from the
TOML file. Use the exact snapshots and completed journals from step 3.

```toml
[accounts.first]
snapshot = "../backup/first/snapshot.json"
state = "first/restore.sqlite"
destination = "first/destination.ini"

[accounts.second]
snapshot = "../backup/second/snapshot.json"
state = "second/restore.sqlite"
destination = "second/destination.ini"
```

Preview offline. Check the owner, participants, roles and contributions
for each album. Add `--show-mappings` to inspect asset IDs.

```bash
./restore/immich-restore-shared --config "$work/recovery.toml"
```

**Reuse** means the owner already restored the album. **Create** means
the shared phase will assemble it from multiple owners. Stop on conflicting
snapshots or missing accounts. An asset owner with no album role can block
recovery. To proceed with other albums, repeat `--album-id SOURCE_ID` for each
allowed album in both preview and apply. Record skipped albums as outstanding
and keep the same shared journal for later selections.

Applying can immediately expose photos to participants. If a contributing
viewer needs temporary editor rights, review the affected albums and append
`--allow-temporary-editor` only if acceptable. Stay available to check access.

```bash
apply_shared() {
    ./restore/immich-restore-shared --config "$work/recovery.toml" \
        --apply --state "$work/shared.sqlite" "$@"
}

apply_shared
```

Repeat the successful shared apply with the same options to verify the live
result. Offline preview always describes the plan from the individual journals.

## 5. Verify before returning to service

- Check each account separately. Open full-size photos, play a long video
  and test a Live Photo. Include duplicate filenames and several dates.
  For an independent byte check, download an original and compare it with
  its archived file using `cmp`.
- Check favourites, visibility, capture dates and GPS. Immich can re-read
  embedded metadata. Edits made in Immich may differ. The upload uses the
  photo's saved capture time when available and the sidecar modification time.
- Check overlapping and empty albums, covers, stack members and primary
  images. Check shared membership from both sides, including a viewer's
  final role. Confirm no temporary editor access remains.
- For an independent inventory, run the following for each destination
  account using separate output directories. Compare active owned checksums
  and album contents. IDs change on import and accessible assets can overlap.

```bash
mkdir -p "$work/first/check" "$work/second/check"
./backup/immich-snapshot --config "$work/first/destination.ini" --output-dir "$work/first/check"
./backup/immich-snapshot --config "$work/second/destination.ini" --output-dir "$work/second/check"
```

Record the recovery point, results and unresolved exclusions. This is a media
and album recovery. Treat locked assets, face associations, partner sharing,
public links and user preferences as outside this procedure. Review sharing
manually before reconnecting clients. Retain the backup and private journals.
Revoke temporary recovery keys when verification is complete.

## Interrupted recovery

**Check temporary editor access first.** If shared apply was interrupted,
inspect the affected album immediately. Normal resume checks pending grants
first. To repair only a pending grant, use the **album owner's** destination
INI, substituting the correct account below.

```bash
./restore/immich-restore-shared --apply --state "$work/shared.sqlite" \
    --recover-viewer "$work/first/destination.ini"
```

A timed-out promotion may still commit after the role first reads as viewer.
If editor access appears, rerun recovery to demote the participant. Only when
the request has finished and the user is confirmed as a viewer, run
`apply_shared --confirm-viewer DESTINATION_ALBUM_ID DESTINATION_USER_ID`
using the IDs from the error. Then resume without the confirmation option.

**Resume with the original inputs.** In a new shell, restore the path
variables and helper definitions above. Check the journal files exist at the
original paths before invoking apply. Repeat just the interrupted command,
including any album selection. Keep the destination quiet.

| Problem | Action |
| --- | --- |
| Outage, timeout or interrupted upload | Wait for a healthy server. Resume checks for an accepted upload by checksum. An unfinished file restarts from the beginning. |
| HTTP 401, 403 or 429 | Correct credentials or permissions for the same user, or wait for rate limiting to clear. |
| Disk full or journal write failed | Restore free space and check journal integrity. A destination write may already have succeeded. |
| Missing or corrupt journal, changed plan, wrong identity or destination drift | Stop and preserve the evidence. Check paths, snapshot, server, user and live album details. A fresh journal can duplicate albums. |
| Unknown album creation outcome | Follow the decision below before retrying. |

Inspect the destination as the owner. Check the pending album's name,
description, membership and creation circumstances. Names alone can repeat.
Append **one** option to the affected individual or shared apply command.

- Confirmed created — use `--adopt-album DESTINATION_ID`. For shared recovery
  the new album must still be empty and private.
- Confirmed absent after the request finished — use
  `--retry-pending-album SOURCE_ID` with the source ID from the error.
- Still uncertain — stop. Preserve the journal and resolve the ambiguity first.

Remove the one-time option on subsequent runs. See the
[restore command reference](README.md#preview-or-apply-a-backup-restore)
for validation and retry details.
