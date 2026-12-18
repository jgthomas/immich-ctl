# Backup and snapshots

Use `immich-archiver` separately for originals and sidecars. Pair each account's
archive with a snapshot from that same account. Keep the snapshots outside
the archive directory. The [recovery runbook](../restore/RECOVERY.md) explains
how to verify the pair offline.

Run the examples from the repository root. See [account setup](../README.md#account-setup)
for commands that connect to Immich.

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
