# Live Immich tests

Run `make test-e2e` from the repository root for single-account and shared recovery.
The larger transfer test has its own target, `make test-e2e-transfer`.
The suite runs separately from normal discovery, CI and mutation testing.

The Make targets use uv to install the locked `e2e` dependency group and run
the tests in the project environment.

Use uv, Python 3.11+, FFmpeg, Docker with Compose v2 or newer and stock
`immich-archiver` on PATH (tested with v0.1.10). Start the local Docker daemon
first. The first run may download the images in docker-compose.yml. The test
uses Immich v3.4.2 without machine learning, random loopback ports and private
temporary credentials. It uses the default local Docker socket and runs the
repository CLIs directly. No account setup or production configuration is needed.

## Single-account recovery (`make test-e2e-single`)

The single-account test uses Pillow to write embedded EXIF and check the
undated fixture.

1. Create a synthetic eleven-file library with a linked MOV and still, two distinct
   photos named alike, hidden and archived assets, and loose media. Create two
   same-name albums with overlapping membership, an empty album and a stack.
2. Export originals and sidecars, then favourite a photo and edit the dates
   of two JPEGs. Change the camera JPEG’s location too. Wait for Immich to
   update the capture times before taking the snapshot.
   This deliberately leaves stale sidecars in the archive. Compare the saved
   album memberships with the fixture using source IDs.
3. Stop the source before preview and restore. Check the snapshot captured the
   cover for each album, stack membership and primary asset. Check that preview
   plans both covers and the complete stack.
4. Restore into a fresh instance. Compare downloaded originals byte for byte
   against the fixtures and decode them with FFmpeg. Check ownership, names,
   visibility, favourites, capture times, sidecar modification times, motion
   linkage and exact album membership.
5. Delete the empty album's mapping from a copy of the completed journal.
   The copy must pass SQLite's structural check, fail restore verification and
   leave the destination unchanged.
6. Repeat with the original SQLite file. Require zero reported uploads and unchanged
   asset, album and stack IDs. Recheck the selected cover on each album,
   stack members and primary asset. Both passes check
   membership via a new destination snapshot and a direct API query.

Both restore passes wait for Immich to extract metadata before checking the
two JPEGs. `camera.jpg` must recover its embedded 2018 capture time (including
the UTC+02:00 offset conversion) and London coordinates despite the source
edits. `date.jpg` has no EXIF. It must retain the photo’s 2010 capture time
from the snapshot despite its stale 2020 sidecar, with no GPS location.
The synthetic Live Photo exercises Immich's link handling.

### Single-account interruption and resume

After the uninterrupted passes, the test restores the same offline archive to
a second empty account with its own SQLite file. A child process runs the real
restore entry point and exits abruptly with `os._exit` at each boundary below.
Each restart continues from the previous interruption. The test compares the
journal with a fresh destination snapshot and rejects attempts to upload bytes
already present, even if server deduplication would hide the extra request.

| Crash point | Expected recovery |
|---|---|
| Three asset mappings committed | All three IDs survive. Upload the remaining originals. |
| Upload accepted before mapping saved | Discover the fourth asset by checksum and record its existing ID. |
| Motion video saved, before the Live Photo still | Reuse the motion ID when linking the still. |
| Stack created before its ID is saved | Match the stack by membership and primary asset. |
| Album creation pending before sending the request | Ordinary resume stops. Confirm absence and explicitly retry. |
| Nonempty album created before its ID is saved | Ordinary resume stops. Verify the album and explicitly adopt it. |
| Cover written before recording verification | Recheck the saved cover and record it. The fixture changes the initial thumbnail before adoption to force a real update. |
| Before marking the full restore complete | Change a verified album cover. Resume must report the conflict, preserve the changed cover and leave the journal incomplete. Restore the original cover and resume successfully. |

After the fourth upload, the test stops the destination Immich service and
runs the CLI while the server is unavailable. The attempt must leave the three
saved mappings intact and the journal incomplete. The test brings Immich back
on the same loopback port with its database and media intact. Recovery must
rediscover the fourth original without uploading it again.

Immediately before the Live Photo still upload, the test installs a SQLite
trigger that rejects the next asset mapping. Immich accepts the still while
the local write fails. The test checks the journal remains incomplete with
the previous mappings intact, removes the trigger and verifies that resume
keeps the accepted ID without repeating the upload.

The final resume and a further repeat use the ordinary CLI. Both must report
zero uploads and preserve all asset, stack and album IDs, original bytes,
metadata and relationships. These crashes occur between requests. They do
not exercise a network disconnect partway through a transfer.

## Interrupted large uploads (`make test-e2e-transfer`)

Run this optional test on Linux with FFmpeg built with libx264. Allow room
for a roughly 267 MiB video in the temporary directory and two restored
copies plus Immich processing and temporary files in Docker storage.

The fixture builds a local archive, sidecars and snapshot directly. It assigns
source IDs so a small JPEG finishes before the video starts. Two fresh accounts
on one disposable destination exercise independent failures. A child process
runs the production restore entry point and counts multipart body bytes after
each socket write returns. Around halfway through the video it either kills
itself with SIGKILL or shuts down the upload socket. The latter must return
the CLI's unknown-outcome error with resume guidance.

After each interruption only the JPEG may appear in the destination snapshot
and SQLite mappings. The journal must have no completion record. Resume must
keep the JPEG's ID, send just one complete video and stay below 128 MiB peak
resident memory for the restore process. The test verifies destination ownership
and checksums, compares the downloaded video byte for byte in chunks and repeats
the ordinary CLI with zero uploads. The memory limit guards against buffering
the entire fixture in the client. It excludes Immich and FFmpeg.

## Independent three-account recovery (`make test-e2e-multi`)

One disposable source hosts admin A, normal user B and normal user C. A and B
enable mutual partner sharing during the test. C only shares through albums.
All three own the same first JPEG independently, plus different images with
matching filenames. Nine albums include private, shared, empty, duplicate-name
and mixed-owner examples. Holiday contains one asset from each account.

A moves one additional photo to trash after adding it to Private A, Family
and Shared empty. The test requires the snapshots to retain that membership
and trash status, the archiver to skip the photo, and the previews to report
its exclusion. Recovery must leave Shared empty with zero members and preserve
all active members of the other two albums.

The test runs the stock archiver separately with each account's key and default
sharing settings. It compares every file and sidecar against its owner's fixture.
It checks snapshot membership, ownership and roles from each user's perspective,
then stops the source and checks each offline restore plan by album ID.

| Account | Archived originals | Other owners' assets in snapshot | Visible albums | Ready owned albums | Deferred owned albums |
|---|---:|---:|---:|---:|---:|
| A | 10 | 4 | 6 | 2 | 2 |
| B | 8 | 5 | 5 | 1 | 2 |
| C | 6 | 5 | 6 | 2 | 0 |

With the source still stopped, the test creates three accounts on a fresh
destination without partner sharing. It applies each restore sequentially
using a separate SQLite file. After all three restores it downloads each
original, checks its bytes and owner, and requires 24 distinct destination
asset IDs. It verifies the five ready albums and their exact memberships.
All five must remain private at this stage, including the previously shared
empty album and collection. The four mixed-owner albums must be absent.

The test compares the SQLite mappings to the source fixture and destination
inventories. It repeats all three restores using the same state files and
requires zero reported uploads and unchanged asset and album IDs.

### Observed sharing behaviour on Immich v3.4.2

- Before partner sharing, A cannot add B's private image to Family even as
  administrator and album owner. After mutual partner sharing the same call
  succeeds. A can also reuse C's image once visible through Holiday.
- Inspect each result from `PUT /albums/{id}/assets`. A successful HTTP request
  can return `no_permission` or `duplicate` for an individual asset.
- C cannot contribute as a viewer (HTTP 400). B changes C to editor with
  `PUT /albums/{id}/user/{userId}`. C adds its own image and B changes C back
  to viewer. The image stays in Holiday. C can contribute as an editor without
  partner sharing.
- Shared albums containing only the owner's originals and shared empty albums
  are ready for individual creation. Their participant roles still need a later
  sharing pass. Four mixed-owner albums need mappings from multiple accounts.

The test selects two albums with repeated `--album-id` options, checks that
other albums remain untouched, then resumes with the full plan. Shared apply
creates four albums and reuses two in total. It uses each
contributor's own key. C contributes as a viewer in three albums. A's Memories
album is reserved for uninterrupted promotion, contribution and demotion
during full apply. B's Memories and Holiday exercise recovery. The test verifies
all nine albums, exact membership, selected covers (including other owners’
photos) and final roles from every participant's
snapshot. It repeats apply without temporary editor permission and checks for
unchanged IDs. With both servers stopped it also checks the offline preview
against the independent restore mappings.

### Shared restore interruption and failure tests

With the source stopped, the multi-account test runs a child process that
exits abruptly at six write boundaries. The child calls the real shared
restore entry point and bypasses Python cleanup using `os._exit`. All recovery
commands use the ordinary CLI against the same destination and SQLite state.

| Interruption or failure | Checks on recovery |
|---|---|
| Before sending an album creation request | Ordinary resume stops. After confirming absence, explicit retry creates one album. |
| After Immich creates an album, before saving its ID | Ordinary resume stops. The empty private album can be adopted without duplication. |
| After recording a promotion, before sending it | Resume retains the grant until explicit confirmation of the viewer role. |
| After promoting a viewer | With the viewer's credentials, individual state and recovery TOML unavailable, the owner can revoke editor access. |
| Owner uses a read-only key | Immich rejects promotion. The viewer stays a viewer and the restore can retry without manual confirmation. |
| Viewer uses a read-only key | Promotion succeeds, the contribution fails, and cleanup restores viewer access. A later attempt adds the missing photo. |
| After demotion, before clearing the grant | Resume retains the grant until explicit confirmation. The contribution survives and a further resume needs no promotion. |
| After the viewer adds their photo, before demotion | Ordinary resume revokes editor access and keeps the photo without another promotion. |

The test checks live roles and both SQLite grant records between attempts.
It checks the album, viewer, owner account and server while recovery is pending,
then requires both records to be absent after cleanup. It covers crashes
around acknowledged writes. It does not simulate a server still processing
a request after a network timeout.

## Debugging

By default the test removes the test's Compose projects, their volumes and the private
temporary directory on success or failure. To keep a failed run for inspection:

```sh
KEEP_FAILED=1 make test-e2e-single
```

The output identifies the temporary directory and unique project names.
The directory contains API keys and database passwords. Keep it private.
From that directory, run the following for each project that started, using
the printed project name and the corresponding source.env or destination.env.

```sh
docker compose --env-file source.env -p PROJECT_NAME ps -a
docker compose --env-file source.env -p PROJECT_NAME down -v
```

Remove the retained directory once finished. Avoid global Docker prune commands.
