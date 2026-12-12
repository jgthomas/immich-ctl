# Live single-account recovery test

Run `make test-e2e` or `make test-e2e-single` from the repository root.
The suite runs separately from normal discovery, CI and mutation testing.

Use Python 3.11+, FFmpeg, Docker with Compose v2 or newer and stock
`immich-archiver` on PATH (tested with v0.1.10). Start the local Docker daemon
first. The first run may download the images in docker-compose.yml. The test
uses Immich v3.4.2 without machine learning, random loopback ports and private
temporary credentials. It uses the default local Docker socket and runs the
repository CLIs directly. No account setup or production configuration is needed.

## What gets checked

1. Create a synthetic ten-file library with a linked MOV and still, two distinct
   photos named alike, hidden and archived assets, and loose media. Create two
   same-name albums with overlapping membership, an empty album and a stack.
2. Export originals and sidecars, then favourite a photo and correct another's
   date. Wait for Immich to update the capture time before taking the snapshot.
   This deliberately leaves stale sidecars in the archive. Compare the saved
   album memberships with the fixture using source IDs.
3. Stop the source before preview and restore. Check the snapshot captured the
   cover for each album, stack membership and primary asset. Check that preview
   explicitly defers their recovery.
4. Restore into a fresh instance. Compare downloaded originals byte for byte
   against the fixtures and decode them with FFmpeg. Check ownership, names,
   visibility, favourites, capture times, sidecar modification times, motion
   linkage and exact album membership.
5. Repeat with the same SQLite file. Require zero reported uploads and unchanged
   asset and album IDs, and verify the destination again. Both passes check
   membership via a new destination snapshot and a direct API query.

The synthetic Live Photo exercises Immich's link handling. Camera-specific
metadata, shared libraries and interrupted writes are outside this suite.

## Debugging

By default the test removes both Compose projects, their volumes and the private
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
