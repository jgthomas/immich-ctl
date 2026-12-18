# Troubleshooting a Google Photos migration

Find the symptom in your reconciliation report, upload audit, log or
validation results. Follow the linked procedure, then return to the
[migration runbook](RUNBOOK.md).

| Finding | What to check |
| --- | --- |
| A numbered `-edited` version is missing | [Find the original and verify its metadata](#recover-omitted-numbered-edits) |
| A file like `IMG_0009(1).PNG` is missing | [Check for its own Takeout metadata](#recover-omitted-numbered-files) |
| A Live Photo has no motion or a clip has no matching still | [Check companion metadata](#check-extracted-companion-metadata), then [recover missing clips](#recover-omitted-companion-videos) |
| A file or sidecar needs closer inspection | [Extract individual ZIP members](#extract-individual-files-for-manual-review) |
| An image looks stretched or its extension disagrees with its contents | [Check image signatures](#repair-misleading-image-extensions) |
| A sidecar names a different file | [Align filenames](#repair-extracted-filenames) |
| Identical files carry album memberships | [Check whether one copy covers all albums](#consolidate-byte-identical-album-copies) |
| Different albums share a title | [Separate duplicate names](#separate-duplicate-album-names) |
| Dates, GPS or album memberships are uncertain | [Review the source associations](#review-ambiguous-metadata-and-album-associations) |
| An upload skipped, replaced or stacked files, or logged a 403 | [Interpret the upload log](#review-upload-behaviour-and-logs) |
| Validation reports missing or unverified data | [Investigate validation findings](#investigate-validation-findings) |

## Before changing files

Run examples from the repository root using the [runbook’s paths](RUNBOOK.md#1-set-the-year-paths-and-account).
Adjust example years and paths to match your export. Keep the original ZIPs
unchanged and store manifests, mappings and backups outside upload folders.
Use `--dry-run` where available to review local changes.

Keep generated `.JSON` sidecars beside their media. Upload with immich-go
through the runbook so it reads those sidecars. Immich web and mobile uploads
ignore them.

After adding a folder, [rebuild the folder list and reconcile](RUNBOOK.md#5-reconcile-all-existing-folders-against-takeout).
After repairs, [repeat reconciliation and the upload audit](RUNBOOK.md#7-repeat-reconciliation-and-audit-the-prepared-upload-folders)
before uploading.

## Missing media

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
  leaves source ZIPs and the existing extraction unchanged. Include the recovery
  folder in the [runbook’s folder list](RUNBOOK.md#5-reconcile-all-existing-folders-against-takeout).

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

## File types and filenames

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

## Albums and metadata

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

## Upload and validation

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

### Investigate validation findings

1. Read the [validator’s exit codes and coverage](README.md#validate-an-extracted-folder-against-immich).
   Exit code `2` includes incomplete checks. It can occur even when the media
   arrived successfully.
2. Confirm the account and folder. Let Immich finish metadata processing,
   then rerun validation for the affected folder with `--details` or `--json`.
3. For a missing file, compare the checksum with the upload log and check for
   skips or replacements before retrying. For a metadata or album discrepancy,
   compare the original Takeout JSON, extracted sidecar and destination asset.
   Check the linked still for a Live Photo video's album memberships.
4. Record unresolved findings and any accepted differences. Repeat the
   [visual checks](RUNBOOK.md#10-validate-and-visually-review) after corrections.
   Keep the source export until backup and recovery have been tested.
