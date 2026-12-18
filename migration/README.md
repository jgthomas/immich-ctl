# Google Photos migration commands

Follow the [migration runbook](MIGRATION.md) to process a year of Takeout
exports. Use this reference for individual commands and troubleshooting.

- [Inspect exports](#describe-a-takeout-export) and [select dates](#select-dates-from-a-takeout-export)
- [Reconcile files](#reconcile-takeout-files-with-extracted-folders) and [resolve findings](#fixes-and-recovery)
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
  Source ZIPs are never modified. Use the [migration runbook](MIGRATION.md) when local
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

## Fixes and recovery

Recover media missed by extraction and correct local files or metadata so Immich
receives the intended photos, videos and album memberships.

Apply only the fixes needed by your reports. Keep the original ZIPs unchanged;
reconcile repaired files and repeat the upload-risk audit before uploading.
Generated `.JSON` sidecars are read by immich-go; Immich web/mobile uploads do
not interpret them. Keep manifests and mappings outside upload folders.

### Recover omitted numbered edits

Recover edited versions missed by extraction when their original files provide
unambiguous metadata.

```bash
./migration/immich-takeout recover --date-range 2022 --extracted /path/to/extracted-2022 \
  --output /path/to/recovered-2022 --dry-run ~/Downloads/takeout-EXPORT-*.zip
```

- Remove `--dry-run` to create a **new**, separate upload-ready folder and a sibling
  `recovered-2022.manifest.json` recording source paths, associations and checksums.
- Recovers missing numbered `-edited` variants only when an exact original has
  unambiguous metadata and a capture date in the selected range. Conflicting
  metadata stays unresolved. Trashed and partner items are excluded; use
  `--include-partner` to include partner items.
- Preserves source album metadata, including narrative/location enrichments.
  Uses immich-go to generate `.JSON` sidecars, then verifies recovered bytes and
  supported metadata before publishing. Conflicting albums remain unresolved.
  Recovery filenames include a checksum prefix to avoid collisions with originals.
- Matching bytes confirm local file coverage only, not metadata or album coverage.
  Other missing files and unclear associations still require review.
- If nothing needs recovery, no output folder is created. Unresolved items with
  unknown dates remain visible across yearly runs; their folder names do not
  establish capture dates.
- Dry runs write nothing and need no immich-go. Recovery contacts no server and
  leaves source ZIPs and the existing extraction unchanged. Upload and validate
  the recovery folder using the commands below.

### Recover omitted numbered files

Recover missing numbered files, such as `IMG_0009(1).PNG`, that have their own
matching Takeout metadata. Run this separately from numbered-edit recovery.

```bash
./migration/immich-takeout recover-numbered --date-range 2022 \
  --extracted /path/to/extracted-2022 --extracted /path/to/recovered-edits-2022 \
  --output /path/to/recovered-numbered-2022 --dry-run ~/Downloads/takeout-EXPORT-*.zip
```

Remove `--dry-run` to recover into a new folder with a companion manifest.
This handles numbered non-edited media such as `photo(1).jpg` or `date(2).gif`,
including files whose Takeout JSON title has no extension. Only files with
unambiguous own metadata and a capture date in the selected range are recovered.
Trashed and partner items are excluded by default; `--include-partner` includes
partner items. Missing, ambiguous or conflicting metadata stays unresolved.

Repeat `--extracted` to check byte coverage across all existing folders. Media
bytes and available metadata are preserved using the same verified extraction
and publication safeguards as edit recovery. Dry runs write nothing and do not
invoke immich-go. Recovery contacts no server. Omit `--extracted` arguments for
folders that do not exist. Include newly recovered folders in subsequent
reconciliation, file-type/filename repair, upload-risk audits and validation;
reapply any album-name mapping repairs before uploading.

### Check extracted companion metadata

Compare motion clips' upload metadata with their matching stills and embedded
dates and GPS to spot discrepancies before upload.

```bash
./migration/immich-check-companions /path/to/extracted-year /path/to/recovered-videos --json \
  > /tmp/companion-check.json 2> /tmp/companion-check-progress.txt
```

- Accepts one or more folders; scans stills for embedded identifiers and matches
  videos globally across those folders. Names and nearby dates never establish links.
- Compares capture dates, GPS, descriptions, favourite/archive flags and full album
  metadata. Multiple still copies combine albums only when their other metadata agrees.
  Conflicts between stills or between a still and the video's embedded metadata remain
  review findings. This checks local consistency, not preservation from Takeout or Immich.
- Separates significant differences from small date/GPS offsets (up to two seconds
  and 0.000051 degrees). Unsupported native fields are listed as unchecked.
  Omitted local Go zero values are treated as defaults, as in local reconciliation.
- Apple capture tags and standard MP4 `creation_time`/`location` tags (including video
  stream tags) are inspected. Conflicting or invalid tags remain unverified, with their
  values recorded in JSON. Container creation time can differ from capture time; this
  uncertainty is a review finding, not an instruction to overwrite the capture date.
- Videos without an identifier or a matching still remain unpaired; they may be
  legitimate standalone videos. No albums or pairing links are inferred for them.
  QuickTime/MP4 probing failures remain visible as errors rather than being skipped.
- Default output is a summary; `--details` includes findings and `--json` includes
  every video, matched stills, hashes and metadata comparisons. Progress goes to stderr;
  JSON `differing_fields` counts each video once per field across both comparisons.
  `--quiet` hides it. `--workers 1` to `8` controls concurrent probes (default: `4`).
  Exit codes: `0` matched or within tolerance, `2` differences/unverified checks,
  `1` operational failure, `130` interrupted.
- Media and sidecars are unchanged; the private local checksum cache may update.
  Stills must still be read to find identifiers. No ZIP scans or server requests occur.
  Input changes during the scan abort the report; keep report files outside upload folders.

### Recover omitted companion videos

Recover motion clips missed by extraction, primarily the video components of
iOS Live Photos, so they can be uploaded alongside their stills. Repair file
types and filenames first so the prepared stills can serve as the metadata reference.

```bash
./migration/immich-takeout recover-companions --date-range "$trial_year" \
  --extracted "$normal_extract" --output "${normal_extract}-recovered-videos" \
  --dry-run --save-plan "${normal_extract}-companions-plan.json" "${archives[@]}"
```

Review the report, then apply its saved decisions without repeating media hashing,
archive metadata inspection or video probing:

```bash
./migration/immich-takeout recover-companions --date-range "$trial_year" \
  --extracted "$normal_extract" --output "${normal_extract}-recovered-videos" \
  --apply-plan "${normal_extract}-companions-plan.json" "${archives[@]}"
```

- Applying the plan recovers into a **new** folder, with a companion manifest
  outside it. Repeat `--extracted` to include other recovery folders in byte coverage.
- Plans require the same ZIPs, folders, output, dates and `--include-unpaired` setting.
  Apply checks archive/file fingerprints, the full extracted-file roster and JSON
  hashes; repairs or other input changes require a new dry run. Recovered bytes
  are still verified against the planned SHA-256 before publication. Plans are
  private files; keep them outside upload folders. No Immich access is needed.
  Existing plan files are never overwritten.
- Both plan options are optional: omit `--save-plan` for an ordinary dry run, or
  omit `--dry-run` and both plan options to scan and recover in one command.
- By default, examines unmatched video and extensionless filenames sharing a stem
  with a supplied still. Shared embedded Live Photo identifiers establish matches;
  filenames alone do not. Conflicting dates, GPS or still metadata remain unresolved.
- Preserves supported prepared metadata and combines albums across matching copies.
  Supply vetted folders with the intended partner/trash filtering already applied.
- Add `--include-unpaired` to also scan unmatched names and recover standalone videos
  with valid embedded capture dates. These use their own metadata and inherit no albums.
- Recovers QuickTime/MP4 containers; other formats remain unresolved.
- Checks dates in UTC, hashes source bytes, skips existing content, and publishes one
  copy per checksum with combined memberships. Prefixes names to avoid collisions.
  Source ZIPs and extracted files are unchanged; no server requests are made.
- Use `--json` for per-file provenance and unresolved findings. Temporary local files
  are used for ffprobe even during dry runs; no recovery output is written.
  Reconcile and audit the resulting folder before uploading. Live Photo presentation
  and pairing still need server validation.

### Extract individual files for manual review

Inspect individual files that need a manual decision about recovery or metadata.
The extractor copies them into a new directory, preserving their paths beneath
Google Photos. Repeat `--member` to select more files, including source JSON if
wanted. Paths are exact and case-sensitive; no wildcard expansion or automatic
sidecar selection is performed.

```bash
./migration/immich-extract-manual /path/to/takeout.zip \
  --member 'Photos from 2022/example.MP4' \
  --output "$manual_extract" --dry-run
```

Remove `--dry-run` to extract. Existing output directories are refused. Extraction
checks ZIP integrity and reports SHA-256 checksums; a failed copy removes the new
output directory. Dry runs only check selections. Source archives are unchanged.
This does not generate upload metadata or infer capture dates, Live Photo links
or albums. For split exports, select the ZIP containing the member. Review the
files and establish metadata from their own embedded data, source JSON or reviewed
evidence; a nearby filename or a still-image companion alone is not proof.

Folder uploads require an immich-go native `.JSON` sidecar beside each media file.
Raw Takeout JSON is a different format. For manual files, prepare only supported,
verified fields and include the required `software` version marker; do not invent
dates or GPS to obtain a clean report. Include the manual folder in reconciliation,
repairs, upload-risk audits, uploads and validation. Uncertain source associations
may remain findings even after a reviewed manual recovery.

### Repair misleading image extensions

Correct misleading JPEG or PNG extensions before the first upload. For example,
JPEGs named `.HEIC` can lose orientation metadata and appear stretched in Immich's
web viewer.

```bash
./migration/immich-repair-filetypes "$normal_extract" \
  --manifest "${normal_extract}-filetypes.json" --dry-run
```

Remove `--dry-run` to apply. The script checks file signatures, renames each media
file and its native JSON sidecar, and changes only JSON `fileName`. Image bytes,
embedded orientation and other JSON fields remain unchanged. JPEG extensions
`.jpg`, `.jpeg` and `.jpe` are accepted; PNG uses `.png`. Other content is left
alone: this is a signature check, not full image decoding or validation.

Missing/invalid sidecars, unsafe paths and destination collisions (including case
variants) stop planning before any writes. The manifest must be outside the upload
folder. It records old/new paths and checksums before renaming and is marked
`complete` afterward. A failure rolls back the current file pair; earlier pairs
may already be complete. A manifest left `planned` needs inspection; rerun with a
new manifest path to finish remaining repairs. Completed pairs are idempotent.
Keep manifests outside upload folders and retain them for review.

Run filename-alias repair afterward, then repeat reconciliation and upload-risk
audits. Folder upload preflight, server validation and audits with `--extracted`
flag remaining JPEG/PNG signature mismatches; Takeout reconciliation does not
check file signatures. This command makes no server requests and does not fix
already uploaded assets; uploading the
same bytes again normally hits checksum deduplication.

### Repair extracted filenames

Align each sidecar's `fileName` with its media filename so stale names do not
cause distinct files to collide during upload.

```bash
./migration/immich-repair-filenames /path/to/extracted-2022
```

Add `--dry-run` to preview. Works recursively on normal or recovered extractions,
changing mismatched `fileName` values in place. Media, sidecar filenames and other
metadata values stay unchanged; rewritten JSON is formatted with two-space indentation.
Already matching sidecars are left untouched, so reruns make no further changes.

All media/sidecar pairs must pass inspection before writing starts. Missing,
ambiguous, incompatible or malformed sidecars and unsupported files stop the run.
Each JSON replacement is atomic and preserves its permissions. No server or
immich-go access is needed; keep the Takeout ZIPs for re-extraction if needed.

This removes stored-name aliases, not duplicate images. Matching basenames in other
folders or on the server can still collide: rerun reconciliation and the upload-risk
audit after repair. It does not repair metadata already uploaded to Immich.

### Consolidate byte-identical album copies

After aligning filenames, consolidate byte-identical copies that carry album
memberships so immich-go can add the retained file to every intended album.

```bash
./migration/immich-repair-duplicates "$normal_extract" --dry-run
```

The command checks checksum groups that carry album memberships. It retains a
copy with every album payload in the group that passes immich-go's default path
exclusions and the local filename and capture-time collision check. Other sidecar
fields must agree, apart from `fileName`. Groups with conflicting metadata, split
memberships or no suitable keeper require manual review. Use reconciliation to
verify memberships against Takeout.

Remove `--dry-run` to move redundant media and their JSON sidecars into the new
sibling folder `${normal_extract}-duplicate-backup`, with a manifest. The command
checks the moved bytes against the plan and restores the files on a mismatch.
Keep the backup outside the upload inputs and rerun the upload audit after applying.

### Separate duplicate album names

Give different source albums distinct titles so their memberships stay separate
in Immich. The default repair appends each source album's UTC date.

```bash
./migration/immich-repair-album-names --title "Trip" \
  --extracted /path/to/extracted --extracted /path/to/recovered \
  --mapping /path/to/album-names.json --dry-run ~/Downloads/takeout-EXPORT-*.zip
```

Remove `--dry-run` to apply. Repeat `--title`, or omit it to handle all duplicate
titles. Suffixes use the source album metadata's `date`, not photo capture dates.
Missing dates, colliding dated names or uncertain memberships stop all writes.
For exports with same-day albums in folders such as `Trip` and `Trip(1)`, add
`--numbered-suffix` to keep `Trip` and name the second album `Trip_1`.
The numbered names must be unique across the export.
To choose the titles yourself, put every source directory in the duplicate title
group in a JSON object such as `{"names":{"Trip":"Summer Trip","Trip(1)":"Winter Trip"}}`.
Pass that file as `--mapping` and add `--use-mapping` to the repair command.
Membership is established by matching media bytes to source album directories.
Only album titles change; media and other sidecar values are preserved. Existing
matching repairs are left untouched. Each sidecar update is atomic; an interrupted
batch can be rerun using the same mapping.

Keep the mapping outside upload folders and reuse it when reconciling:

```bash
./migration/immich-takeout reconcile --date-range 2022 \
  --extracted /path/to/extracted --extracted /path/to/recovered \
  --album-map /path/to/album-names.json ~/Downloads/takeout-EXPORT-*.zip
```

The mapping is checked against the original source directories and must give each
mapped album a distinct title across the export.
This script makes no server requests and does not rename existing Immich albums.
Reapply it after re-extraction or additional recovery, then audit prepared folders.

### Review ambiguous metadata and album associations

Review uncertain dates and album memberships before accepting them for upload.
A file can match the source bytes while its metadata association remains uncertain.
For example, one extensionless Takeout JSON title can match a JPG and a GIF;
immich-go creates separate sidecars using the same timestamp. Accept that timestamp
only after review. Filename repair gives the files distinct upload names but does
not establish which source metadata belongs to each file.

Album checks use exact-byte source copies. Edited versions can inherit their
original's albums even when Takeout does not repeat the edit in every album folder.
A reported extra membership is therefore not proof it is wrong: check Google
Photos or explicitly accept the difference before removing memberships.

Photo GPS and album locations are separate. An album location does not establish
where every photo was taken, and album-only coordinates need no photo-GPS repair.
Keep genuinely unresolved files out of upload folders unless their uncertainty is
explicitly accepted; record the paths and decision for later validation.

### Review upload behaviour and logs

Use the logs to understand skips, replacements and errors before deciding whether
to retry an upload.

- Byte-identical copies may be skipped; compare distinct checksums rather than
  expecting one server asset per local file.
- Existing checksum matches retain their current capture date, description, GPS
  and favourite/archive state; rerunning an upload is not a metadata repair.
  Validate those assets separately, especially after an interrupted upload.
- Different bytes with the same upload filename and a capture time within roughly
  five seconds can trigger replacement or skipping, including against trash.
  Filename repair removes aliases but does not eliminate every collision; review
  the prepared-folder audit before uploading. Larger files do not prove higher quality.
- The pinned immich-go version can stack same-stem, same-time images of different
  formats despite the burst/RAW/HEIC `NoStack` settings. Assets remain separate; use **Unstack** in
  Immich's web interface if the grouping is unwanted.
- The pinned immich-go version attempts to resume server jobs even with job
  pausing disabled by the wrappers.
  This can log a thumbnail-job **403** after successful uploads. The wrapper returns
  a failure for logged errors: inspect the actual entry and validate uploaded files
  before retrying. Asset, metadata, album and stack failures still require attention.
- Native sidecars can omit empty descriptions, zero coordinates and false flags.
  The server validator reports those values as unverified rather than assuming
  they were preserved; compare with original Takeout metadata when needed.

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
