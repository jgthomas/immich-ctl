# Immich utilities

Check an account or create an album from known asset IDs.

Run the examples from the repository root. See [account setup](../README.md#account-setup)
for commands that connect to Immich.

## Test Immich credentials

Confirm that the server is reachable and that the key belongs to the intended
account. The command makes one read-only request and prints the account name,
email and user ID.

```bash
./utilities/immich-ping --config ~/.config/immich-ctl/ACCOUNT.ini
```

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
