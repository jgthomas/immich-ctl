"""Run explicitly with make test-e2e-transfer."""

import hashlib
import json
import signal
import sqlite3
import sys
import unittest
from contextlib import closing
from http.client import HTTPConnection
from uuid import uuid4

from helpers import ROOT, cli, run, trial

MIB = 1024 * 1024


class Transfer(unittest.TestCase):
    def test_interrupted_video(self):
        with trial() as (self.work, start):
            self.make_backup()
            server = start("transfer")
            # Let failures reach trial() so KEEP_FAILED can retain the fixture.
            for mode in ("kill", "disconnect"):
                print(f"Testing {mode} during upload", flush=True)
                self.exercise(server.add_user(mode), mode)

    def make_backup(self):
        self.archive = self.work / "archive"
        self.archive.mkdir()
        self.photo = self.archive / "first.jpg"
        self.video = self.archive / "large.mp4"
        ffmpeg = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24"]
        run(self.work, *ffmpeg, "-frames:v", "1", self.photo)
        # Constant bitrate padding keeps encoding cheap and file size predictable.
        run(
            self.work,
            *ffmpeg,
            "-t",
            "35",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-b:v",
            "64M",
            "-minrate",
            "64M",
            "-maxrate",
            "64M",
            "-bufsize",
            "8M",
            "-x264-params",
            "nal-hrd=cbr",
            self.video,
        )
        self.size = self.video.stat().st_size
        self.assertTrue(250 * MIB <= self.size <= 500 * MIB)
        print(f"Generated {self.size / MIB:.1f} MiB video", flush=True)

        # Restore orders independent assets by ID. Put the checkpoint first.
        owner = str(uuid4())
        self.first, self.large = sorted([str(uuid4()), str(uuid4())])
        self.checksums = {}
        assets = []
        for source, path in [(self.first, self.photo), (self.large, self.video)]:
            with path.open("rb") as stream:
                self.checksums[source] = hashlib.file_digest(stream, "sha1").hexdigest()
            date = "2020-01-02T12:00:00.000Z"
            sidecar = dict(
                id=source,
                ownerId=owner,
                originalFileName=path.name,
                fileCreatedAt=date,
                fileModifiedAt=date,
            )
            path.with_name(path.name + ".json").write_text(json.dumps(sidecar))
            assets.append(
                dict(
                    id=source,
                    owner_id=owner,
                    checksum_kind="content",
                    checksum=self.checksums[source],
                    visibility="timeline",
                    is_trashed=False,
                    original_filename=path.name,
                    file_created_at=date,
                )
            )
        self.snapshot = self.work / "snapshot.json"
        self.snapshot.write_text(
            json.dumps(
                dict(
                    schema_version=1,
                    checksum_algorithm="sha1",
                    account_id=owner,
                    assets=assets,
                    albums=[],
                    stacks=[],
                )
            )
        )

    def exercise(self, dest, mode):
        state = self.work / f"{mode}.sqlite"
        args = [
            "--archive",
            self.archive,
            "--snapshot",
            self.snapshot,
            "--apply",
            "--config",
            dest.config,
            "--state",
            state,
        ]
        child = [sys.executable, ROOT / "tests/e2e/interrupt_transfer.py"]

        def check_state(stage, complete):
            with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as db:
                rows = db.execute("SELECT owner FROM restore_complete").fetchall()
                self.assertEqual(rows, [(dest.owner,)] if complete else [])
                saved = dict(
                    db.execute("SELECT source, destination FROM restore_ids WHERE kind='asset'")
                )
            expected = [self.first, self.large] if complete else [self.first]
            self.assertCountEqual(saved, expected)
            _, data = dest.snapshot(f"{mode}-{stage}")
            self.assertCountEqual(
                [(a["id"], a["checksum"], a["owner_id"], a["is_trashed"]) for a in data["assets"]],
                [(saved[k], self.checksums[k], dest.owner, False) for k in expected],
            )
            return saved

        error = run(
            self.work,
            *child,
            mode,
            str(self.size),
            *args,
            expected=-signal.SIGKILL if mode == "kill" else 1,
        )
        self.assertEqual(error.count("upload started"), 2, error)
        self.assertRegex(error, r"interrupted \d+")
        if mode == "disconnect":
            self.assertIn("Upload outcome unknown. Resume to check the destination.", error)
            self.assertNotIn("Traceback", error)
        partial = check_state("partial", False)
        output = run(self.work, *child, "resume", str(self.size), *args)
        self.assertIn("(1 uploaded)", output)
        peak = int(output.split("peak KiB ")[1].strip())
        self.assertLess(peak, 128 * 1024, "Restore process exceeded 128 MiB RSS")
        print(f"{mode}: resumed at {peak / 1024:.1f} MiB peak RSS", flush=True)
        saved = check_state("resumed", True)
        self.assertEqual(partial[self.first], saved[self.first])
        self.verify_original(dest, saved[self.large])
        self.assertIn("(0 uploaded)", cli(self.work, "restore/immich-restore", *args))
        self.assertEqual(check_state("repeat", True), saved)

    def verify_original(self, dest, identity):
        with closing(HTTPConnection("127.0.0.1", dest.port, timeout=60)) as conn:
            conn.request("GET", f"/api/assets/{identity}/original", headers={"x-api-key": dest.key})
            with conn.getresponse() as response, self.video.open("rb") as stream:
                self.assertEqual(response.status, 200)
                while chunk := stream.read(MIB):
                    self.assertTrue(
                        response.read(len(chunk)) == chunk,
                        f"Mismatch at byte {stream.tell() - len(chunk)}",
                    )
                self.assertEqual(response.read(1), b"")


if __name__ == "__main__":
    unittest.main()
