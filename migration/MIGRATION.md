# Google Photos to Immich migration runbook

Use this to migrate a Google Takeout export one year at a time and verify
what arrived in Immich. Check the [requirements](../README.md#requirements)
before starting.

Run from the repository root in Bash, using all ZIP parts from the same export.
`--output` creates a new folder. `--extracted` reads an existing folder.
Add `--dry-run` to extraction, recovery or repair commands to preview local changes.
Work on one account at a time. For every server command, use the INI file
containing the Immich server URL and that account's API key. See
[account setup](../README.md#account-setup) for setup.

## 1. Set the year, paths and account

Keep the album mapping outside upload folders.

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

## 2. Query and audit the export

Check candidate counts, albums and numbered
files with suffixes like `(1)` before the extension, such as `IMG_0009(1).PNG`.

```bash
./migration/immich-takeout query --date-range "$trial_year" "${archives[@]}"
./migration/immich-takeout audit "${archives[@]}"
```

## 3. Extract the year

Keep the generated media and JSON sidecars together.

```bash
./migration/immich-takeout extract --date-range "$trial_year" \
  --output "$normal_extract" "${archives[@]}"
```

## 4. Recover omitted edits and ordinary numbered files separately

Preview with
`--dry-run` if needed. A `recover: 0` result needs no extraction. Unresolved files
with unknown dates can belong to other years.

```bash
./migration/immich-takeout recover --date-range "$trial_year" --extracted "$normal_extract" \
  --output "$recovered_edits" "${archives[@]}"
recovery_inputs=(--extracted "$normal_extract")
if [[ -d "$recovered_edits" ]]; then recovery_inputs+=(--extracted "$recovered_edits"); fi
./migration/immich-takeout recover-numbered --date-range "$trial_year" \
  "${recovery_inputs[@]}" \
  --output "$recovered_numbered" "${archives[@]}"
```

## 5. Reconcile all existing folders against Takeout

Build reusable folder arguments
and save the report. Inspect missing files and metadata/album findings. Include
any manually recovered files in `$manual_extract`. Rebuild these arguments if
you add a folder later.

```bash
folders=(); inputs=()
for folder in "$normal_extract" "$recovered_edits" "$recovered_numbered" "$recovered_videos" "$manual_extract"; do
  [[ -d "$folder" ]] || continue
  folders+=("$folder")
  inputs+=(--extracted "$folder")
done
./migration/immich-takeout reconcile --date-range "$trial_year" "${inputs[@]}" \
  "${archives[@]}" > "/tmp/immich-$trial_year-reconcile.txt" 2>&1
```

## 6. Resolve findings and repair file types and filenames

Use [fixes and recovery](README.md#fixes-and-recovery)
for album names and manual recovery. If reconciliation or the upload audit flags
identical files carrying album memberships, see [Consolidate byte-identical album copies](README.md#consolidate-byte-identical-album-copies).
Record accepted uncertainties. These repairs change the local extraction, preserving
media bytes.

After these repairs, use [companion recovery](README.md#recover-omitted-companion-videos)
for omitted motion clips, primarily the short videos that accompany iOS
Live Photos. Rebuild the step 5 folder arguments after adding a folder.

```bash
for folder in "${folders[@]}"; do
  ./migration/immich-repair-filetypes "$folder" --manifest "${folder}-filetypes.json" || break
  ./migration/immich-repair-filenames "$folder" || break
done
./migration/immich-check-companions "${folders[@]}" --json \
  > "/tmp/immich-$trial_year-companions.json" \
  2> "/tmp/immich-$trial_year-companions-progress.txt"
```

Review the [extracted companion check](README.md#check-extracted-companion-metadata)
before uploading. Exit code `2` means the check completed with findings to review.
Exit code `1` means the check failed to complete.

## 7. Repeat reconciliation and audit the prepared upload folders

Reuse the album
mapping if one was created. Resolve or explicitly accept findings in both reports
before proceeding. The uploader does not enforce audit results.

```bash
album_args=()
if [[ -f "$album_map" ]]; then album_args=(--album-map "$album_map"); fi
./migration/immich-takeout reconcile --date-range "$trial_year" "${inputs[@]}" \
  "${album_args[@]}" "${archives[@]}" > "/tmp/immich-$trial_year-reconcile.txt" 2>&1
./migration/immich-takeout audit --date-range "$trial_year" --config "$config" \
  "${inputs[@]}" "${archives[@]}" > "/tmp/immich-$trial_year-upload-audit.txt" 2>&1
```

## 8. Preview each upload

Check expected uploads, duplicates, albums and stacking.
These previews contact Immich but upload no media.

```bash
for folder in "${folders[@]}"; do
  ./migration/immich-upload-folder "$folder" --config "$config" --dry-run || break
done
```

## 9. Upload each prepared folder

If a command fails, inspect its log before
continuing with the remaining folders. Don't blindly retry an upload.

```bash
for folder in "${folders[@]}"; do
  ./migration/immich-upload-folder "$folder" --config "$config" || break
done
```

## 10. Validate and visually review

Allow server processing to finish and inspect
the saved results. Check dates, GPS, albums, image orientation, stacks, GIFs and
video playback. A checksum match alone does not verify their presentation.

```bash
for folder in "${folders[@]}"; do
  ./migration/immich-validate-folder "$folder" --config "$config" \
    > "/tmp/${folder##*/}-validation.txt" 2>&1
done
```

Keep the ZIPs and Google Photos until independent backup and restore testing are complete.
