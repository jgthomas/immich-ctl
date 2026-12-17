# immich-ctl

Standalone scripts for Immich and Google Photos Takeout archives.

## Requirements

- **Python 3.11+**. The Takeout script uses `datetime.UTC`, introduced in Python 3.11.
- No third-party runtime packages.
- For server commands: your Immich server URL and an API key.
- For extraction, recovery and upload: the [pinned `immich-go` version](.github/workflows/ci.yml) on PATH.
- For `recover-companions` scanning/planning: `ffprobe` on PATH (from FFmpeg).
  Applying a saved plan does not require it; immich-go is not invoked.
- For `immich-check-companions`: `ffprobe` on PATH; no server access is needed.
- For development: [uv](https://docs.astral.sh/uv/).

## Development

From the repository root:

```bash
uv sync --locked --dev --group mutation
make check
uv run --locked ruff format .
```

Checks include:

- Unit tests and Hypothesis property tests on synthetic archives.
- Extraction/recovery integration tests when `immich-go` is installed; mandatory
  against the pinned version in a separate CI job.
- Ruff lint and formatting checks.
- Mypy type checking for the scripts and shared modules.
- Installed-command `--help` smoke checks.
- Mutmut mutation testing of shared helpers in `immich_ctl/`.

Mutation tests run on copies of the helpers; the extensionless CLI scripts are
not mutated. Surviving mutations may reveal missing assertions or equivalent
behaviour and do not fail the checks. Local output shows a summary; full output
is saved to `mutants/check.log`. Inspect survivors with:

```bash
uv run --locked --no-sync mutmut results
uv run --locked --no-sync mutmut browse
```

GitHub Actions runs the standard checks on Python 3.11–3.14 using synthetic data
and no Immich credentials. Mutation testing runs locally through `make check`
only.
Run `make test-e2e` separately for the [live Docker recovery tests](tests/e2e/README.md).
They create their own local accounts and synthetic media. Run
`make test-e2e-transfer` separately to exercise interrupted large video uploads.

## Migration runbook

Use this workflow to migrate a Takeout export one year at a time, review what will
upload, and verify what arrived in Immich.

Run from the repository root in Bash, using all ZIP parts from the same export.
`--output` creates a new folder; `--extracted` reads an existing folder.
Add `--dry-run` to extraction, recovery or repair commands to preview local changes.
Work on one account at a time. For every server command, use the INI file
containing the Immich server URL and that account's API key.

1. **Set the year, paths and account.** Keep the album mapping outside upload folders.

   ```bash
   trial_year=2022
   archives=(~/Downloads/takeout-EXPORT-*.zip)
   normal_extract="$HOME/Pictures/immich-$trial_year"
   recovered_edits="${normal_extract}-recovered"
   recovered_numbered="${normal_extract}-recovered-numbered"
   recovered_videos="${normal_extract}-recovered-videos"
   manual_extract="${normal_extract}-manual"
   album_map="$HOME/Pictures/immich-$trial_year-album-names.json"
   config="$HOME/.config/immich-ctl/ACCOUNT.ini"
   ```

2. **Query and audit the export.** Check candidate counts, albums and numbered
   files with suffixes like `(1)` before the extension, such as `IMG_0009(1).PNG`.

   ```bash
   ./immich-takeout query --date-range "$trial_year" "${archives[@]}"
   ./immich-takeout audit "${archives[@]}"
   ```

3. **Extract the year.** Keep the generated media and JSON sidecars together.

   ```bash
   ./immich-takeout extract --date-range "$trial_year" \
     --output "$normal_extract" "${archives[@]}"
   ```

4. **Recover omitted edits and ordinary numbered files separately.** Preview with
   `--dry-run` if needed. A `recover: 0` result needs no extraction; unresolved files
   with unknown dates can belong to other years.

   ```bash
   ./immich-takeout recover --date-range "$trial_year" --extracted "$normal_extract" \
     --output "$recovered_edits" "${archives[@]}"
   recovery_inputs=(--extracted "$normal_extract")
   if [[ -d "$recovered_edits" ]]; then recovery_inputs+=(--extracted "$recovered_edits"); fi
   ./immich-takeout recover-numbered --date-range "$trial_year" \
     "${recovery_inputs[@]}" \
     --output "$recovered_numbered" "${archives[@]}"
   ```

5. **Reconcile all existing folders against Takeout.** Build reusable folder arguments
   and save the report; inspect missing files and metadata/album findings. Include
   any manually recovered files in `$manual_extract`; rebuild these arguments if
   you add a folder later.

   ```bash
   folders=(); inputs=()
   for folder in "$normal_extract" "$recovered_edits" "$recovered_numbered" "$recovered_videos" "$manual_extract"; do
     [[ -d "$folder" ]] || continue
     folders+=("$folder")
     inputs+=(--extracted "$folder")
   done
   ./immich-takeout reconcile --date-range "$trial_year" "${inputs[@]}" \
     "${archives[@]}" > "/tmp/immich-$trial_year-reconcile.txt" 2>&1
   ```

6. **Resolve findings and repair file types and filenames.** Use [fixes and recovery](#fixes-and-recovery)
   for album names and manual recovery. If reconciliation or the upload audit flags
   identical files carrying album memberships, see [Consolidate byte-identical album copies](#consolidate-byte-identical-album-copies).
   Record accepted uncertainties. These repairs change the local extraction, preserving
   media bytes.

   After these repairs, use [companion recovery](#recover-omitted-companion-videos)
   for omitted motion clips, primarily the short videos that accompany iOS
   Live Photos. Rebuild the step 5 folder arguments after adding a folder.

   ```bash
   for folder in "${folders[@]}"; do
     ./immich-repair-filetypes "$folder" --manifest "${folder}-filetypes.json" || break
     ./immich-repair-filenames "$folder" || break
   done
   ./immich-check-companions "${folders[@]}" --json \
     > "/tmp/immich-$trial_year-companions.json" \
     2> "/tmp/immich-$trial_year-companions-progress.txt"
   ```

   Review the [extracted companion check](#check-extracted-companion-metadata)
   before uploading. Exit code `2` means the check completed with findings to review.
   Exit code `1` means the check failed to complete.

7. **Repeat reconciliation and audit the prepared upload folders.** Reuse the album
   mapping if one was created. Resolve or explicitly accept findings in both reports
   before proceeding; the uploader does not enforce audit results.

   ```bash
   album_args=()
   if [[ -f "$album_map" ]]; then album_args=(--album-map "$album_map"); fi
   ./immich-takeout reconcile --date-range "$trial_year" "${inputs[@]}" \
     "${album_args[@]}" "${archives[@]}" > "/tmp/immich-$trial_year-reconcile.txt" 2>&1
   ./immich-takeout audit --date-range "$trial_year" --config "$config" \
     "${inputs[@]}" "${archives[@]}" > "/tmp/immich-$trial_year-upload-audit.txt" 2>&1
   ```

8. **Preview each upload.** Check expected uploads, duplicates, albums and stacking;
   these previews contact Immich but upload no media.

   ```bash
   for folder in "${folders[@]}"; do
     ./immich-upload-folder "$folder" --config "$config" --dry-run || break
   done
   ```

9. **Upload each prepared folder.** If a command fails, inspect its log before
   continuing with the remaining folders; don't blindly retry an upload.

   ```bash
   for folder in "${folders[@]}"; do
     ./immich-upload-folder "$folder" --config "$config" || break
   done
   ```

10. **Validate and visually review.** Allow server processing to finish and inspect
    the saved results. Check dates, GPS, albums, image orientation, stacks, GIFs and
    video playback; a checksum match alone does not verify their presentation.

    ```bash
    for folder in "${folders[@]}"; do
      ./immich-validate-folder "$folder" --config "$config" \
        > "/tmp/${folder##*/}-validation.txt" 2>&1
    done
    ```

Keep the ZIPs and Google Photos until independent backup and restore testing are complete.

## Test Immich credentials

Check that you can reach Immich and that the API key belongs to the intended account.

Create a private config from [account.example.ini](account.example.ini):

```bash
mkdir -p ~/.config/immich-ctl
chmod 700 ~/.config/immich-ctl
install -m 600 account.example.ini ~/.config/immich-ctl/ACCOUNT.ini
```

Replace `ACCOUNT` with a name for the account. Edit the file with your HTTPS
Immich URL and API key, then run:

```bash
./immich-ping --config ~/.config/immich-ctl/ACCOUNT.ini
```

Use a separate INI file per user. `--config` is required.
Ping makes one read-only request and prints the account name, email and user ID.

All commands and subcommands support `--help`.

## Describe a Takeout export

Use the year and album counts to plan the migration and spot gaps between the
export's metadata and its media files.
Supply all ZIP parts from **one person's export** together:

```bash
./immich-describe-takeout ~/Downloads/takeout-EXPORT-*.zip

# List unresolved metadata and unpaired files:
./immich-describe-takeout --details ~/Downloads/takeout-EXPORT-*.zip

# Save the report:
./immich-describe-takeout ~/Downloads/takeout-EXPORT-*.zip > takeout-report.txt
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
./immich-takeout query --date-range 2022 ~/Downloads/takeout-EXPORT-*.zip

# Preview extraction without writing files:
./immich-takeout extract --date-range 2022 --output /path/to/extracted-2022 \
  --dry-run ~/Downloads/takeout-EXPORT-*.zip

# Extract media and generated JSON metadata to a new or empty folder:
./immich-takeout extract --date-range 2022 --output /path/to/extracted-2022 \
  ~/Downloads/takeout-EXPORT-*.zip

# Simulate an upload using the account INI described below:
./immich-takeout upload --date-range 2020,2022 \
  --config ~/.config/immich-ctl/ACCOUNT.ini --dry-run ~/Downloads/takeout-EXPORT-*.zip
```

- Remove `--dry-run` to upload. Extraction is optional; uploads read ZIPs directly.
  Source ZIPs are never modified. Use the extracted-folder runbook when local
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
./immich-takeout reconcile --date-range 2022 \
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
./immich-takeout recover --date-range 2022 --extracted /path/to/extracted-2022 \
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
./immich-takeout recover-numbered --date-range 2022 \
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
./immich-check-companions /path/to/extracted-year /path/to/recovered-videos --json \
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
./immich-takeout recover-companions --date-range "$trial_year" \
  --extracted "$normal_extract" --output "${normal_extract}-recovered-videos" \
  --dry-run --save-plan "${normal_extract}-companions-plan.json" "${archives[@]}"
```

Review the report, then apply its saved decisions without repeating media hashing,
archive metadata inspection or video probing:

```bash
./immich-takeout recover-companions --date-range "$trial_year" \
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
./immich-extract-manual /path/to/takeout.zip \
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
./immich-repair-filetypes "$normal_extract" \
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
./immich-repair-filenames /path/to/extracted-2022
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
./immich-repair-duplicates "$normal_extract" --dry-run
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
./immich-repair-album-names --title "Trip" \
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
./immich-takeout reconcile --date-range 2022 \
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
./immich-takeout audit ~/Downloads/takeout-EXPORT-*.zip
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
./immich-takeout audit --config /path/to/account.ini --date-range 2022 \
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
./immich-upload-folder /path/to/extracted-2022 \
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
./immich-validate-folder /path/to/extracted-2022 \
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

## Snapshot assets and album memberships

Record the account's asset inventory and album memberships so you can compare
changes after phone sync or rebuild relationships from a backup.

```bash
./immich-snapshot --config "$config" --output-dir /path/to/snapshots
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
if the referenced assets fall outside the snapshot scope. See the restore
command below for the relationships it can recreate.

## Preview or apply a backup restore

For step-by-step instructions, follow the [Immich recovery runbook](RECOVERY.md).

Check one account’s `immich-archiver` archive against its saved
`immich-snapshot` before setting up a destination:

```bash
./immich-restore --archive /path/to/account/archive --snapshot /path/to/snapshot.json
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
./immich-restore --archive /path/to/account/archive --snapshot /path/to/snapshot.json \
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
./immich-restore-shared --config recovery.toml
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
./immich-restore-shared --config recovery.toml --apply --state shared.sqlite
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
./immich-restore-shared --apply --state shared.sqlite --recover-viewer first/destination.ini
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

## Create an album and add existing photos

Group specific assets for review or rebuild an album from known asset IDs.
Supply exact UUIDs as positional arguments or in a whitespace-separated text file.

```bash
./immich-album --name "Repair review" --config "$config" \
  --ids-file /path/to/asset-ids.txt --dry-run
./immich-album --name "Repair review" --config "$config" \
  ASSET_UUID_1 ASSET_UUID_2
./immich-album --album-id ALBUM_UUID --config "$config" \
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
