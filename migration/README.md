# Google Photos migration commands

Follow the [migration runbook](RUNBOOK.md) to process a year of Takeout
exports. Use this reference for routine commands and the
[troubleshooting guide](TROUBLESHOOTING.md) to investigate findings.

- [Inspect exports](#describe-a-takeout-export) and [select dates](#select-dates-from-a-takeout-export)
- [Reconcile files](#reconcile-takeout-files-with-extracted-folders) and [resolve findings](TROUBLESHOOTING.md)
- [Audit upload risks](#audit-takeout-files-and-upload-risks), [upload](#upload-an-extracted-folder) and [validate](#validate-an-extracted-folder-against-immich)
- [Shared checksum cache](#shared-local-checksum-cache)

Run the examples from the repository root. See [account setup](../README.md#account-setup)
for commands that connect to Immich.

## Describe a Takeout export

Use the year and album counts to plan the migration and spot gaps between the
export's metadata and its media files.
Supply all ZIP parts from **one person's export** together:

```bash
./migration/immich-describe-takeout ~/Downloads/takeout-EXPORT-*.zip

# List unresolved metadata and unpaired files:
./migration/immich-describe-takeout --details ~/Downloads/takeout-EXPORT-*.zip

# Save the report:
./migration/immich-describe-takeout ~/Downloads/takeout-EXPORT-*.zip > takeout-report.txt
```

The script reads filenames and JSON without extracting or modifying the archive.
When interpreting the report:

- Year and album totals count metadata items, deduplicated by Google Photos ID.
- Capture years use UTC; missing, zero or conflicting dates are `Unknown`.
- Confirmed albums have album metadata; possible album folders are listed separately.
- File coverage uses conservative filename matching. An unmatched item is not
  necessarily missing; an unpaired file might be an edit or Live Photo clip.
- File inventory counts are separate from metadata totals. The report does not
  check media contents, identify visual duplicates or predict immich-go imports.

## Select dates from a Takeout export

Use capture dates to work through the export in batches. `immich-takeout` can
query, extract or upload the selected dates.

Pass all ZIP parts from one export together. Dates are UTC and
inclusive: `2022`, `2022-07`, `2022-07-15`, `2020,2022`, or
`2022-07-15,2023-01-05`.

```bash
# Read-only counts and albums; add --list to list selected sidecars:
./migration/immich-takeout query --date-range 2022 ~/Downloads/takeout-EXPORT-*.zip

# Preview extraction without writing files:
./migration/immich-takeout extract --date-range 2022 --output /path/to/extracted-2022 \
  --dry-run ~/Downloads/takeout-EXPORT-*.zip

# Extract media and generated JSON metadata to a new or empty folder:
./migration/immich-takeout extract --date-range 2022 --output /path/to/extracted-2022 \
  ~/Downloads/takeout-EXPORT-*.zip

# Simulate an upload using the account INI from the main README:
./migration/immich-takeout upload --date-range 2020,2022 \
  --config ~/.config/immich-ctl/ACCOUNT.ini --dry-run ~/Downloads/takeout-EXPORT-*.zip
```

- Remove `--dry-run` to upload. Extraction is optional; uploads read ZIPs directly.
  Source ZIPs are never modified. Use the [migration runbook](RUNBOOK.md) when local
  filename, file-type or album-name repairs are needed; direct ZIP uploads bypass them.
- Extraction creates year/month folders and `.JSON` metadata compatible with
  `immich-go upload from-folder`.
- Extraction and direct ZIP uploads reject matching basenames/sizes with different
  contents before starting, checking the whole export across all dates. Identical
  album copies are allowed. Check the reported paths and process unsafe groups
  separately with their metadata.
- Queries count metadata IDs across all states, excluding unknown/conflicting
  dates. A separate file table counts directly matched media, candidate edited
  variants and their total. Edits without their own metadata inherit dates only
  from an unambiguous original in the same folder, with matching extension and
  duplicate index. These counts do not predict immich-go's extraction or upload.
- Extraction dry runs only report the plan; upload dry runs contact the server.
- Extraction and direct ZIP uploads cache successful whole-export collision checks
  in `$XDG_CACHE_HOME/immich-ctl/collisions` (normally `~/.cache/immich-ctl/collisions`).
  This includes extraction dry runs; no extraction output is written. Changed ZIP
  identity, size, timestamps, input sets or checker code require a fresh check.
  The cache assumes downloaded ZIPs remain unchanged; it does not rehash entire
  archives on each use. Metadata is always read afresh and immich-go still performs
  its own processing. An unavailable or invalid cache falls back to checking.
  Use `--no-cache` to bypass cache reads/writes, `--refresh-cache` to rebuild a pass,
  or `--timings` to print phase durations to stderr. Deleting the cache is safe.
- Archived items are included; trashed/unmatched items are excluded. Add
  `--include-partner` to include partner-shared media.
- Uploads sync albums, set `--overwrite=false` and leave server jobs running.
  This flag does **not** disable immich-go's filename/time replacement heuristic;
  review the upload-risk audit before uploading.
- Logs go to `./logs/`; use `--log-file FILE` for a new custom path.
  Recorded errors cause a failing exit status even if immich-go returns success;
  partial output is retained for investigation.
- Upload dry-run console reports say `Would upload` and label metadata processing
  as simulated. The report appears after the preview finishes; raw logs retain
  immich-go's original wording.
- Credentials use a private temporary config. Ambient immich-go config and
  `IMMICH_GO_*` settings are ignored.

## Reconcile Takeout files with extracted folders

Compare the prepared folders with the original Takeout to catch missing media,
changed metadata and unexpected files before uploading.

```bash
./migration/immich-takeout reconcile --date-range 2022 \
  --extracted /path/to/extracted-2022 --extracted /path/to/recovered-2022 \
  ~/Downloads/takeout-EXPORT-*.zip
```

- Repeat `--extracted` for normal and recovery folders; omit folders not yet created.
  The report compares SHA-256 checksums, including renamed and byte-identical copies.
- Lists missing selected media, conflicting source metadata and local JSON problems.
  Rejected own sidecars block inherited edit dates and remain named exceptions.
  Unknown dates, ambiguous associations and unpaired files appear separately as
  **export-wide exceptions**, without assigning dates from folder names.
- Checks identical content across date ranges, including other years, before
  certifying selected files. Possible album folders without metadata stay unresolved.
  Every local media file is accounted for; unexpected files are classified as
  outside-date, excluded, unresolved source content or unmatched to the export.
- Compares source capture dates, descriptions, GPS, favourite/archive flags and
  exact album associations with generated sidecars, including album descriptions
  and locations. Photo GPS and album locations are checked separately; album
  locations are not assumed to be photo GPS. Handles omitted zero values,
  EXIF-to-Google photo GPS fallbacks and identical album copies.
  Unclassified source files are listed separately; other metadata fields are unverified.
- Album-folder copies count as separate source files; distinct checksum counts are
  also shown. Metadata records without matching media filenames are listed separately.
- Add `--details` to list all files and export-wide exceptions, or `--json` for the full report.
  Trashed/partner items are excluded when their metadata is consistent; add
  `--include-partner` to include partner items.
- Reads source media and local files without writing files, invoking immich-go or
  contacting Immich. Checksums read selected media, export-wide exceptions and
  relevant files from other dates,
  so large exports can take time. Exit `0` means the report was generated, even with findings;
  operational errors return `1`. These are local extraction checks; use the validator
  below to check Immich after upload.

## Audit Takeout files and upload risks

Use the export audit to find files that may need recovery. Before uploading, audit
the prepared folders against Immich to spot collisions and other upload risks.

```bash
./migration/immich-takeout audit ~/Downloads/takeout-EXPORT-*.zip
```

Pass all ZIP parts from one export. The read-only report counts numbered media
such as `IMG_0009(1).PNG` and `-edited` variants by capture year, separating direct sidecar matches,
candidate original sidecars, ambiguous associations and missing metadata.
Add `--details` for filenames and proposed sidecars, or `--json` for the full report.
Files with unresolved, missing or conflicting dates appear under `Unknown`.
Duplicate album titles across source directories are listed separately for the
whole export. Choose distinct titles for separate albums, or explicitly accept a merge.

Potentially affected edits are filename-based candidates for the numbered-edit
matching issue, not confirmed extraction failures. Literal parentheses are
preserved; numbering does not prove duplication. Other edit suffixes are not
recognised. Album-folder copies count separately; repeated ZIP entries count once.
The audit reads filenames and JSON only, without extraction or server access.

Add `--config` for a read-only comparison with your Immich library:

```bash
./migration/immich-takeout audit --config /path/to/account.ini --date-range 2022 \
  --extracted /path/to/extracted-2022 ~/Downloads/takeout-EXPORT-*.zip
```

- Warns when existing checksums have metadata that immich-go will leave unchanged.
- Warns about different-checksum filename/time matches: larger incoming files can
  replace and permanently delete existing assets; equal/smaller files can be skipped
  and their albums attached to the existing asset.
- Checks possible collisions within the input and reports uncertain comparisons.
- Warns about ambiguous source titles used by the input and multiple destination
  albums sharing a relevant title. One matching destination album is normal reuse.
- Flags identical input bytes with differing album memberships. For prepared
  folders, also flags identical files carrying any albums, even when memberships
  agree: the pinned immich-go version can queue an empty asset ID for a skipped
  local duplicate and fail an entire album request. `immich-upload-folder` blocks this case before
  previews or uploads. Prepare one copy per checksum with all required memberships;
  keep the other copies outside upload folders. No files are removed automatically.
- Repeat `--extracted` for recovery/reviewed folders. Omit it to inspect archive
  candidates, whose filenames can differ from the prepared uploads.

Server comparisons fetch fresh metadata in paginated batches, with individual
reads for matching assets missing from the metadata batch. Unchanged local media
can reuse the shared checksum cache described below. `--date-range` filters archive
candidates; supplied upload folders are always audited in full, with warnings for
files outside the requested dates. Numbered-file counts remain export-wide. Findings are snapshot warnings,
not an upload guarantee; successful reports return exit status zero even with
warnings. No source/extraction files or server data are changed. Use `--details` or `--json` for findings.
Server scope includes trash, matching immich-go's inventory; locked and
external-library assets are excluded. Trashed checksum matches are flagged because
they may prevent an active upload. Native sidecar omissions are reported as unverified
when comparing existing metadata; the audit does not infer zero/false source values.

Numbered-file and server-risk reports share one archive summary inspection per
audit invocation. It is kept only in memory, checked against ZIP fingerprints
before reuse, and rebuilt on the next command. Selected source sidecars and media
are still read separately when needed for full metadata and checksum checks.

## Upload an extracted folder

Upload reviewed media with its prepared metadata and album memberships. Keep the
media and `.JSON` sidecars together and preview the upload first.

```bash
./migration/immich-upload-folder /path/to/extracted-2022 \
  --config ~/.config/immich-ctl/ACCOUNT.ini --dry-run
```

Remove `--dry-run` to upload. The command reads folders recursively and uses
sidecar album associations, without creating albums from year/month folders.
It disables overwrite, leaves server jobs running, and uses the same private
credential handling as Takeout uploads. Dry runs contact the server; both modes
write logs to `./logs/` or a new `--log-file FILE` outside the source folder.
Dry-run console reports use the same simulated-action labels as Takeout uploads.
Both modes reject missing/incompatible native sidecars, unreadable or unsupported
files and paths containing glob characters (`*`, `?`, brackets or backslashes).
Parenthesised `(n)` suffixes are allowed. Keep the `software` version marker in
manually prepared native sidecars and reconcile their fields before uploading.
Prepare verified copies with safe names when necessary; source files are not renamed.
Recorded errors or malformed logs produce a failing exit status even if immich-go
returns success.
Source files are not modified. Metadata fidelity depends on immich-go and Immich;
keep the original Takeout ZIPs.

## Validate an extracted folder against Immich

Check that the uploaded media, supported metadata and expected album memberships
are present in the intended Immich library.

```bash
./migration/immich-validate-folder /path/to/extracted-2022 \
  --config ~/.config/immich-ctl/ACCOUNT.ini
```

- Matches media by SHA-1 checksum, including archived and hidden assets; partner
  copies and trashed/locked assets do not confirm an upload.
- Compares explicit JSON capture dates, descriptions, GPS (within 0.00001 degrees),
  favourite/archive flags and album memberships. Missing supported fields are
  reported as unverified, including omitted zero coordinates and false flags;
  their source values cannot be established from the native sidecar alone.
- Reports missing files, ambiguous matches, differences and incomplete checks.
  Unsupported metadata (including tags), XMP, unreadable sidecars and skipped files
  cannot establish complete validation. Album names are checked; duplicate names
  cannot identify a particular album, and extra memberships are allowed.
  Album descriptions, locations and other nested album fields are explicitly
  unchecked and produce an `incomplete` result.
- A Live Photo video's expected albums may be supplied by its server-linked
  still image. Only active images owned by the same user qualify; filenames
  and dates do not establish a link. The video's own metadata is still checked
  separately. JSON results record contributing still IDs as `album_membership_via`.
- Add `--details` to list passing files too, or `--json` for the full report.
  Exit codes: `0` all available checks passed, `2` findings/incomplete checks,
  `1` operational error; interrupted runs return `130`.
- Server inventories and metadata are read in batches. Temporary connection
  failures and HTTP 429/500/502/503/504 responses get up to three attempts, with
  short delays. `--timeout` sets the timeout per request (default: 30 seconds).
- Progress goes to stderr; `--quiet` hides it without affecting JSON output.
  Unchanged local hashes and the latest progress are saved in
  `${XDG_CACHE_HOME:-~/.cache}/immich-ctl/validation/`. Rerun the same command
  after a failure to reuse those hashes. Server metadata, album memberships and
  local sidecars are always checked afresh. Use `--checkpoint /path/to/state.sqlite3`
  to choose the checkpoint, or `--no-checkpoint` to disable it. Keep checkpoints
  outside upload folders; they contain local paths and hashes, not API keys.
- Reads local files and contacts Immich without changing either. Metadata jobs
  may need to finish before rerunning. This does not test playback, visual
  duplicates, original downloads or backup restoration. Keep the Takeout ZIPs.

## Shared local checksum cache

Reuse hashes for unchanged local files so repeated checks spend less time
reading media.

Reconciliation, prepared-folder upload-risk audits and validation share SHA-1 and
SHA-256 hashes in `${XDG_CACHE_HOME:-~/.cache}/immich-ctl/local-hashes.sqlite3`.
The first read computes both hashes; later commands reuse them only when the
canonical path, device, inode, size, mtime and ctime still match. Numbered recovery
also benefits when checking existing extracted files.

The cache contains local paths and hashes, is created with private permissions,
and stays outside supplied extraction folders. Sidecars, album expectations,
archive contents and server data are not cached here. Missing, unavailable or
invalid cache entries fall back to hashing; deleting the database is safe.
Set `IMMICH_CTL_NO_HASH_CACHE=1` to disable this shared cache. Validation's existing
checkpoint remains separate; `--no-checkpoint` disables both caches for validation.
Checks and dry runs may update the private cache, but leave source and extraction
files unchanged. Reading source ZIP media and scanning embedded Live Photo IDs
can still take time.
