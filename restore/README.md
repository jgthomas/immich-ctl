# Immich restore commands

For step-by-step instructions, follow the [Immich recovery runbook](RECOVERY.md).
Start with [individual accounts](#preview-or-apply-a-backup-restore), then
[reconcile shared albums](#preview-or-apply-shared-album-recovery).

Run the examples from the repository root. See [account setup](../README.md#account-setup)
for commands that connect to Immich.

## Preview or apply a backup restore

Check one account’s `immich-archiver` archive against its saved
`immich-snapshot` before setting up a destination:

```bash
./restore/immich-restore --archive /path/to/account/archive --snapshot /path/to/snapshot.json
```

The preview runs offline. It matches sidecars by source asset ID, checks the
originals against the snapshot checksums, and validates the metadata needed
to upload each asset. It lists complete owned albums, including empty
albums, and reports members that depend on another account. It exits with status
1 if it finds a problem such as a missing original, an unverifiable checksum or
ambiguous identical content.

Long operations report progress on stderr after 1,000 items or 10 seconds,
whichever comes first. Updates occur between items, so a large video can take
longer. Each phase shows elapsed time and a percentage when its total is
known. During apply, the counts distinguish newly uploaded originals from
those verified and reused on the destination.

```text
Checking archive originals: 12,000 / 55,797 (21.5%)  elapsed 0:03:42
Restoring originals: 8,000 / 55,797 (14.3%) (7,850 uploaded, 150 reused)  elapsed 0:42:16
```

Use `--quiet` on either restore command to hide periodic updates. The normal
summary and errors remain visible.

The default scope is all non-trashed assets owned by the snapshot account.
The snapshot retains trash status and album membership. Individual and shared
restores report how many trashed members they exclude from each affected album.
A full restore keeps the remaining members and creates an empty album if every
member was trashed. If the saved cover was trashed, Immich chooses a cover from
the remaining photos or videos. Missing active originals still fail validation.

If an asset has several archive copies, the preview
uses the first copy whose bytes and required upload metadata pass validation.
Supply `--asset-ids-file FILE` to check a subset with one source ID per line.
The preview includes linked Live Photo motion assets and defers albums with
members outside the selection. It rejects a Live Photo whose motion video is
visible on the timeline because Immich would hide the video when linking it. Supply the directory containing the originals
and sidecars as `--archive`, with the snapshot JSON kept separately.

To restore the verified plan, use a destination account and a private state
file outside the archive. Run one account at a time. Start with a fresh
destination account for a complete recovery test.

```bash
./restore/immich-restore --archive /path/to/account/archive --snapshot /path/to/snapshot.json \
  --apply --config /path/to/destination.ini --state /path/to/restore.sqlite
```

The command checks the archive before contacting the destination. It uploads originals first, including motion
videos before their Live Photo stills. It then restores stacks and complete owned albums.
It uses snapshot visibility and preserves recorded filenames and known
favourites. It verifies destination ownership, reported checksums, filenames,
visibility, known favourite state, motion links, and exact album membership.
For capture time it uses the snapshot when available and the sidecar otherwise.
The modification time comes from the sidecar. Immich may rederive capture
times from embedded metadata.

**Album covers.** After verifying membership, restore maps each saved cover
to its destination asset and checks the result in Immich. A saved cover must
belong to that album. When the snapshot has no cover ID, Immich chooses the
cover. Albums deferred in preview remain deferred during individual apply.

**Stacks.** Restore recreates each complete stack and verifies its exact
members and primary asset. A stack with trashed or unselected members is
deferred as a whole. A partial selection ignores entirely unrelated stacks.
Invalid primary IDs, duplicate members, overlapping stacks and references
to missing or foreign assets fail preview. On the destination, an exact
match can be reused after an interrupted write. Restore stops on conflicting
stacks so it cannot silently merge them or replace their primary assets.

If a previously verified cover changes or a saved stack disappears or
changes, investigate before continuing. To add these relationships to an
older restore, repeat the original commands using the same snapshots and
state files, first for each account and then for shared albums. Older journals
without a relationship record accept the plan once. Subsequent runs must
match that plan, even if it contained no covers or stacks.

To resume, repeat the same command with the **same state file**. It binds the
plan and mappings to the destination account and checks that saved assets and
albums still match. Keep that file after a successful run if you may repeat
the restore. A new state file represents a new run and can create new albums
even when names match those already on the destination.

For a new restore, choose a path that does not exist. Let the command create
the SQLite file. Both restore commands reject empty files and check existing
journals for SQLite corruption. Individual restore also checks completed
mappings against the saved completion digest before resuming. Older completed
journals need the exact original snapshot for their first verification.

If a journal check fails, keep the file and check the snapshot, destination
and state paths. Investigate before proceeding. A lost file or a missing row
in a partially completed journal can be indistinguishable from work that
has never started. Do not delete the journal to bypass an error.

If a progress write fails, fix the storage problem and resume with the same
journal. Immich may already have accepted the change. Check any outstanding
temporary editor access immediately. For an uncertain album creation, use
the recovery options below.

Temporary connection failures, truncated HTTP responses and HTTP 429,
500, 502, 503 or 504 on reads get up to three attempts. Uploads and other
writes are sent once. For HTTP 401 or 403, check the destination credentials
and permissions. For HTTP 429, wait before resuming. After an outage or
timeout, resume once the destination is healthy. An upload may have succeeded
even if the response failed. Resume checks the destination by checksum first.

If album creation was interrupted and its outcome is unknown, inspect the
destination before resuming. If the album exists, add `--adopt-album DESTINATION_ID`
to verify and record it. If you have confirmed that no album was created,
add `--retry-pending-album SOURCE_ID` to retry that creation. Use the source ID
from the error message. Cross-account album resolution and sharing permissions
are outside this command's current scope.

## Preview or apply shared album recovery

Shared apply reports verification progress by distinct destination original.
An original in several selected albums counts once.

After completing each individual restore, run the shared preview with both
Immich servers offline if desired. It reads local files only. Use a TOML file
such as `recovery.toml` with one section per restored account. Paths are
relative to the TOML file or absolute. Labels are for display. Preview requires
no keys and can omit the destination entries.

```toml
[accounts.first]
snapshot = "first/snapshot.json"
state = "first/restore.sqlite"
destination = "first/destination.ini"

[accounts.second]
snapshot = "second/snapshot.json"
state = "second/restore.sqlite"
destination = "second/destination.ini"

[accounts.third]
snapshot = "third/snapshot.json"
state = "third/restore.sqlite"
destination = "third/destination.ini"
```

```bash
./restore/immich-restore-shared --config recovery.toml
```

Add `--show-mappings` to list the source and destination asset IDs for each
contributor. Use the exact snapshot files from the full restores. Each successful full
`immich-restore --apply` records the destination server and user and a digest
covering the snapshot, restore identity and final ID mappings. For older state
files, repeat the original full restore against the same destination with the
same state file to verify and upgrade it. Subset restores and unfinished runs
do not provide a completion record.

The preview checks for distinct accounts on a common source and destination,
compares shared album copies by ID, and resolves contributions through each
owner's mappings. **Reuse** means the individual restore created the album
and its sharing still needs configuring. **Create** means a mixed-owner album
was deferred. Only active members count towards contributions. A viewer whose
only contributions are in trash keeps viewer access throughout. A viewer
contributing active assets may need temporary editor access.
Missing accounts, conflicting snapshots, unavailable contributors and invalid
state result in a nonzero exit. Resolve discrepancies before proceeding.

Use `--album-id SOURCE_ID` in both preview and apply to select a shared album.
Repeat the option for multiple albums. For example, a source album can contain
a partner's photo even though the partner has no album role. Restore cannot
reproduce that contribution without changing access, so it blocks that album.
Select the other albums explicitly to proceed. All three account states and
snapshot consistency checks still apply. Reuse the same shared state for later
selections.

The default preview shows the plan from the individual restores, even after
shared recovery. It ignores the optional `destination` paths. To apply, supply
each account's destination INI as above and a new private state path separate
from the three individual state files. The source server can stay offline.

```bash
./restore/immich-restore-shared --config recovery.toml --apply --state shared.sqlite
```

Apply checks the destination identities, originals used by shared albums and
existing albums before sharing. It checks previously verified covers from
both the individual and shared journals across the selected albums before
making new changes. Each contributor adds their own photos and
videos. After verifying membership and participant roles, the album owner
sets and verifies the saved cover using the contributor's mapped asset ID.
The snapshots must agree on the cover. Private albums and partner sharing
are left alone. Run against a quiet destination.
Concurrent edits can cause conflicts or expose changes to invited participants.

**Temporary editor access.** If preview identifies a contributing viewer,
review the affected albums before adding `--allow-temporary-editor` to the
apply command. This briefly grants that person editing rights to the album.
The command records the grant before attempting it and restores viewer access
even if adding assets fails. A crash or network failure can leave editor access
in place. Check permissions immediately and resume with the same state file.
On resume, the command checks for pending demotions before loading individual
restore states or other participants' credentials. To repair only the pending
grant with the album owner's destination INI, run

```bash
./restore/immich-restore-shared --apply --state shared.sqlite --recover-viewer first/destination.ini
```

This verifies the saved server, owner identity and album ownership. Older
grants without saved owner details require normal resume with the original
configuration and individual states. A promotion denied with HTTP 401 or 403
reports the denial and can be retried after correcting permissions.

If a promotion timed out, a viewer status alone cannot rule out a delayed
promotion. The command keeps the recovery record and stops. If editor access
appears, rerun normally to demote the user. Only after confirming the request
has finished and the user is a viewer, run the same apply command with
`--confirm-viewer ALBUM_ID USER_ID` using the destination IDs from the error.
This verifies the role and resolves only the pending grant. Resume without
that option. Album writes also require Immich to explicitly report no public
link. A missing or unknown link status blocks sharing.

Repeat the same command with the same shared state to resume or verify.
If creation has an unknown outcome, inspect the destination first. Use
`--adopt-album DESTINATION_ID` for the confirmed new empty private album, or
`--retry-pending-album SOURCE_ID` only after confirming creation failed.
Keep all state files and snapshots private. Completed albums with changed
participants or membership require investigation before continuing.
