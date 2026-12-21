# Immich utilities

Check an account, upload selected files or create an album from known asset IDs.

Run the examples from the repository root. See [account setup](../README.md#account-setup)
for commands that connect to Immich.

## Test Immich credentials

Confirm that the server is reachable and that the key belongs to the intended
account. The command makes one read-only request and prints the account name,
email and user ID.

```bash
./utilities/immich-ping --config ~/.config/immich-ctl/ACCOUNT.ini
```

## Upload selected files

Choose the destination account and pass one or more photo or video paths.
Quote paths containing spaces. The shell can also expand globs.

```bash
config=~/.config/immich-ctl/ACCOUNT.ini
./utilities/immich-upload --config "$config" --dry-run "Family trip.jpg" clip.mp4
./utilities/immich-upload --config "$config" "Family trip.jpg" clip.mp4
```

The dry run reads the configuration and checks filenames and file contents
locally without contacting Immich. Use `immich-ping` to confirm the account.
All files are checked before sending any. Directories, symlinks, empty files
and unrecognised media extensions are rejected.

Uploads go to the timeline. Immich can extract embedded metadata. The command
supplies the file modification time as the fallback date. It leaves local
files untouched and does not pair Live Photos or import sidecars.

A live run checks the selected checksums against the configured account in
batches of 100 before sending any files. The offline preview cannot detect
server duplicates. A match in trash stops the batch for review. New uploads
include a checksum header. Existing assets are never replaced or deleted.

Each result includes an ID for use with `immich-album`. The command checks
the returned asset ID, owner, checksum and trash status before reporting it.

| Result | Meaning |
| --- | --- |
| UPLOADED | Immich confirmed creation of a new asset. |
| EXISTING | Identical content was already present or appeared earlier in this batch. |
| RECONCILED | The upload response was uncertain and a subsequent lookup verified the file on the server. |

Identical files are sent at most once under the first filename. The command
never automatically resends an uncertain upload. If verification fails, it
stops with a nonzero exit code and leaves earlier uploads in place. Check
the destination before retrying.

## Create an album and add existing photos

Group specific assets for review or rebuild an album from known asset IDs.
Supply exact UUIDs as positional arguments or in a whitespace-separated text file.

```bash
./utilities/immich-album --name "Repair review" --config "$config" \
  --ids-file /path/to/asset-ids.txt --dry-run
./utilities/immich-album --name "Repair review" --config "$config" \
  ASSET_UUID_1 ASSET_UUID_2
./utilities/immich-album --album-id ALBUM_UUID --config "$config" \
  --ids-file /path/to/more-ids.txt
```

A name creates an album or reuses a single owned album with that exact name.
Duplicate names require `--album-id`. No IDs creates an empty album. Repeat
`--ids-file` to combine files; repeated IDs are deduplicated. IDs must be UUID v4.
All selected assets must be owned by the configured account and outside trash;
preflight checks every ID before any writes. A dry run performs only reads.

Existing memberships are accepted on repeat runs. Photos remain in their
original timeline and albums.

Additions run in batches of 100. A partial failure stops further batches and returns
nonzero, listing failed and unattempted IDs. Requests are not automatically retried.
The album ID is printed before additions; after an interruption or uncertain network
outcome, inspect the album and rerun with `--album-id`. An already-created album is
left intact if adding assets fails. Concurrent album creation can still produce
identical titles; avoid running two creators for the same name simultaneously.
