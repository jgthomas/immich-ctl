"""Exercise the backup command with fake credentials, a stub exporter and real local files."""

import fcntl
import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from immich_ctl import backup
from tests.test_restore import upload_metadata


class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "ImmichBackup"
        self.root.mkdir()
        self.config = self.base / "backup.toml"
        self.volume = str(uuid4())
        self.people = {"first": str(uuid4()), "second": str(uuid4())}
        self.config.write_text(f"""[backup]
root = "{self.root}"
filesystem_uuid = "{self.volume}"
minimum_free_gib = 1
""")
        for label, user in self.people.items():
            with self.config.open("a") as fp:
                fp.write(f"""[accounts.{label}]
directory = "{label}"
user_id = "{user}"
config = "{label}.ini"
""")
            (self.base / f"{label}.ini").write_text(
                f"[immich]\nserver=https://example.invalid\napi_key=private-{label}\n"
            )
        self.stub("findmnt", f"#!/bin/sh\necho {self.volume}\n")
        self.stub(
            "immich-archiver",
            """#!/usr/bin/env python3
import os, sys
from pathlib import Path
folder = Path(sys.argv[2])
assert sys.argv[1] == "--dir"
assert any(fd.resolve() == folder.parents[1] for fd in Path("/proc/self/fd").iterdir())
label = folder.parent.name
assert os.environ["IMMICH_URL"] == "https://example.invalid/api"
assert os.environ["IMMICH_API_KEY"] == "private-" + label
assert "private-" not in repr(sys.argv)
print("downloaded 12, skipped 5",flush=True)
print("exporter:",os.environ["IMMICH_API_KEY"],file=sys.stderr)
print("Downloaded: 12, skipped: 5")
with (Path(__file__).parent / "events").open("a") as fp:
    print(label, *sys.argv[3:], file=fp)
if os.environ.get("FAIL") == label:
    sys.exit(1)
""",
        )
        self.enterContext(patch.dict(os.environ, PATH=f"{self.base}:{os.environ['PATH']}", FAIL=""))
        self.enterContext(patch.object(backup.shutil, "disk_usage")).return_value.free = 3 * 2**30
        self.read = self.enterContext(patch.object(backup.Client, "read", autospec=True))
        self.read.side_effect = lambda client, path: {"id": self.people[client.key[8:]]}
        self.snapshot = self.enterContext(
            patch.object(backup.snapshot, "snapshot", side_effect=self.capture)
        )

    def stub(self, name, contents):
        path = self.base / name
        path.write_text(contents)
        path.chmod(0o700)

    def capture(self, client, started):
        label = client.key[8:]
        with (self.base / "events").open("a") as fp:
            print("snapshot", label, file=fp)
        return {
            "account_id": self.people[label],
            "assets": [],
            "albums": [],
            "checksum_algorithm": "sha1",
            "schema_version": 1,
        }

    def invoke(self, *args, expected=0):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            code = backup.main(["--config", str(self.config), *args])
        self.assertEqual(code, expected, output.getvalue())
        self.assertNotIn("private-", output.getvalue())
        return output.getvalue()

    def status(self, label="first"):
        return json.loads((self.root / label / "backup-status.json").read_text())

    def test_order_incremental_failure_and_manual_refresh(self):
        self.invoke("--verify")
        self.assertEqual(
            (self.base / "events").read_text().splitlines(),
            ["snapshot first", "snapshot second", "first", "second"],
        )
        first, second = self.status(), self.status("second")
        self.assertEqual(first["last_verified"]["snapshot"], first["last_success"]["snapshot"])
        old = self.root / "first/archive/old.jpg"
        old.write_bytes(b"keep")
        os.environ["FAIL"] = "first"
        self.invoke("--refresh-sidecars", expected=1)
        self.assertEqual(self.status()["last_success"], first["last_success"])
        self.assertEqual(self.status()["last_attempt"]["status"], "archive_failed")
        self.assertNotEqual(self.status("second")["last_success"], second["last_success"])
        self.assertEqual(len(list((self.root / "first/snapshots").glob("*.json"))), 2)
        self.assertEqual(old.read_bytes(), b"keep")
        self.assertIn("second --refresh-sidecars", (self.base / "events").read_text())

    def test_preview_without_writes(self):
        output = self.invoke("--account", "second", "--dry-run")
        self.assertNotIn("downloaded 12", output)
        self.assertIn("Downloaded: 12, skipped: 5", output)
        self.assertIn("exporter: [REDACTED]", output)
        self.snapshot.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual((self.base / "events").read_text(), "second --dry-run\n")

    def test_offline_verification_detects_changed_original_and_snapshot(self):
        owner = self.people["first"]
        identity = str(uuid4())
        data = self.capture(backup.Client("", "private-first", 30), None)
        data["assets"] = [
            {
                "owner_id": owner,
                "id": identity,
                "is_trashed": False,
                "checksum_kind": "content",
                "checksum": hashlib.sha1(b"photo").hexdigest(),
                "visibility": "timeline",
            }
        ]
        self.snapshot.side_effect = None
        self.snapshot.return_value = data
        self.invoke("--account", "first", expected=1)
        folder = self.root / "first/archive"
        photo = folder / "a.jpg"
        photo.write_bytes(b"photo")
        (folder / "a.jpg.json").write_text(json.dumps(upload_metadata(identity, owner, "a.jpg")))
        self.invoke("--account", "first")
        (self.base / "first.ini").unlink()
        (self.base / "immich-archiver").unlink()
        self.read.reset_mock()
        args = ("--account", "first", "--verify-only")
        self.assertIn("1 originals verified", self.invoke(*args))
        verified = self.status()["last_verified"]
        photo.write_bytes(b"other")
        self.assertIn("Checksum mismatch", self.invoke(*args, expected=1))
        self.assertEqual(self.status()["last_verified"], verified)
        self.assertEqual(self.status()["last_verification_attempt"]["status"], "failed")
        photo.write_bytes(b"photo")
        path = self.root / "first" / verified["snapshot"]
        path.write_text(path.read_text() + " ")
        self.assertIn("contents have changed", self.invoke(*args, expected=1))
        self.read.assert_not_called()

    def test_mismatched_account_skips_only_that_user(self):
        self.read.side_effect = None
        self.read.return_value = {"id": self.people["second"]}
        self.invoke(expected=1)
        self.assertFalse((self.root / "first").exists())
        self.assertEqual(self.status("second")["last_attempt"]["status"], "success")

    def test_snapshot_failure_skips_download(self):
        self.snapshot.side_effect = backup.ValidationError("scan failed")
        self.invoke("--account", "first", expected=1)
        self.assertEqual(self.status()["last_attempt"]["status"], "snapshot_failed")
        self.assertEqual(
            datetime.fromisoformat(self.status()["last_attempt"]["finished_at"]).tzinfo, UTC
        )
        self.assertFalse((self.base / "events").exists())

    def test_refuse_wrong_volume_low_space_and_busy_root(self):
        self.stub("findmnt", "#!/bin/sh\necho wrong\n")
        self.assertIn("filesystem", self.invoke(expected=1))
        self.stub("findmnt", f"#!/bin/sh\necho {self.volume}\n")
        with patch.object(backup.shutil, "disk_usage") as usage:
            usage.return_value.free = 10
            self.assertIn("GiB", self.invoke(expected=1))
        fd = os.open(self.root, os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertIn("running", self.invoke(expected=1))
        finally:
            os.close(fd)
        self.read.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_refuse_unmanaged_directory_or_symlink(self):
        folder = self.root / "first"
        folder.mkdir()
        (folder / "archive").symlink_to(self.base)
        self.assertIn("Unsafe", self.invoke(expected=1))
        (folder / "archive").unlink()
        (folder / "archive").mkdir()
        self.assertIn("without status", self.invoke(expected=1))
        self.read.assert_not_called()

    def test_successful_exporter_missing_last_page_preserves_previous_success(self):
        self.invoke("--account", "first")
        previous = self.status()["last_success"]
        owner = self.people["first"]
        data = self.capture(backup.Client("", "private-first", 30), None)
        assets = [{"id": str(uuid4()), "owner_id": owner, "is_trashed": False} for _ in range(1001)]
        data["assets"] = assets + [
            {"id": str(uuid4()), "owner_id": owner, "is_trashed": True},
            {"id": str(uuid4()), "owner_id": self.people["second"], "is_trashed": False},
        ]
        self.snapshot.side_effect = None
        self.snapshot.return_value = data
        folder = self.root / "first/archive"
        for i, asset in enumerate(assets[:1000]):
            (folder / f"{i}.jpg.json").write_text(json.dumps({"id": asset["id"], "ownerId": owner}))
            (folder / f"{i}.jpg").write_bytes(b"photo")
        args = ("--account", "first")
        self.assertIn("missing 1 of 1001", self.invoke(*args, expected=1))
        self.assertEqual(self.status()["last_success"], previous)
        self.assertEqual(self.status()["last_attempt"]["status"], "archive_failed")
        (folder / "1000.jpg.json").write_text(
            json.dumps({"id": assets[-1]["id"], "ownerId": owner})
        )
        self.assertIn("missing 1 of 1001", self.invoke(*args, expected=1))
        (folder / "1000.jpg").write_bytes(b"photo")
        self.assertIn("1001 active owned originals", self.invoke(*args))
        self.assertNotEqual(self.status()["last_success"], previous)

    def test_nested_archive_symlink_stops_exporter(self):
        self.invoke("--account", "first")
        previous = self.status()["last_success"]
        year = self.root / "first/archive/2026"
        year.mkdir()
        (year / "2026-01").symlink_to(self.base)
        self.assertIn("Unsafe archive symlink", self.invoke("--account", "first", expected=1))
        self.assertEqual(self.status()["last_success"], previous)
        self.assertEqual((self.base / "events").read_text().splitlines().count("first"), 1)

    def test_cross_device_directory_rejected(self):
        (self.root / "2026").mkdir()
        with self.assertRaisesRegex(ValueError, "Unexpected filesystem"):
            backup.check_archive_tree(self.root, self.root.stat().st_dev + 1)

    def test_private_paths_timestamps_and_status(self):
        with patch.object(backup.os, "replace", wraps=os.replace) as publish:
            self.invoke("--account", "first", "--verify")
        base = self.root / "first"
        for args in publish.call_args_list:
            temp, final = args.args
            self.assertEqual(temp.parent, base)
            self.assertEqual(final, base / "backup-status.json")
        status = self.status()
        self.assertEqual(status["account_id"], self.people["first"])
        self.assertEqual(status["schema_version"], 1)
        self.assertEqual(status["last_attempt"]["status"], "success")
        self.assertEqual(status["last_attempt"]["snapshot"], status["last_success"]["snapshot"])
        for key in ("last_attempt", "last_verification_attempt"):
            self.assertEqual(datetime.fromisoformat(status[key]["finished_at"]).tzinfo, UTC)
        for field in ("last_success", "last_verified"):
            stamp = datetime.fromisoformat(status[field]["completed_at"])
            self.assertEqual(stamp.tzinfo, UTC)
            self.assertTrue((base / status[field]["snapshot"]).is_file())
        self.assertEqual(status["last_verification_attempt"]["status"], "success")
        self.assertEqual(
            status["last_verification_attempt"]["snapshot"], status["last_success"]["snapshot"]
        )
        self.assertEqual(self.snapshot.call_args.args[1].tzinfo, UTC)
        for path in (base, base / "archive", base / "snapshots", base / "backup-status.json"):
            self.assertEqual(path.stat().st_mode & 0o077, 0)

    def test_verify_refuses_unsafe_snapshot_paths_and_wrong_owner(self):
        args = ("--account", "first", "--verify-only")
        self.assertIn("No successful backup", self.invoke(*args, expected=1))
        self.invoke("--account", "first")
        base = self.root / "first"
        status = self.status()
        path = base / status["last_success"]["snapshot"]
        other = base / "elsewhere.json"
        path.rename(other)
        path.symlink_to(other)
        self.assertIn("symlinked snapshot", self.invoke(*args, expected=1))
        path.unlink()
        data = json.loads(other.read_bytes())
        data["account_id"] = self.people["second"]
        path.write_text(json.dumps(data))
        self.assertIn("another account", self.invoke(*args, expected=1))
        for ref in ("elsewhere.json", "snapshots/../elsewhere.json", str(other)):
            status["last_success"]["snapshot"] = ref
            (base / "backup-status.json").write_text(json.dumps(status))
            self.assertIn("No valid last successful snapshot", self.invoke(*args, expected=1))

    def test_bad_sidecar_and_wrong_snapshot_owner_block_success(self):
        args = ("--account", "first")
        self.invoke(*args)
        previous = self.status()["last_success"]
        folder = self.root / "first/archive/2026/2026-01"
        folder.mkdir(parents=True)
        bad = folder / "broken.jpg.json"
        bad.write_bytes(b"{")
        self.assertIn("Invalid sidecar", self.invoke(*args, expected=1))
        self.assertEqual(self.status()["last_success"], previous)
        bad.unlink()
        self.invoke(*args)
        self.snapshot.side_effect = None
        self.snapshot.return_value = {"account_id": self.people["second"]}
        self.assertIn("different account", self.invoke(*args, expected=1))

    def test_status_write_failure_leaves_last_good_file_intact(self):
        self.invoke("--account", "first")
        previous = self.status()
        with patch.object(backup.os, "replace", side_effect=OSError("read-only")):
            self.assertIn("read-only", self.invoke("--account", "first", expected=1))
        self.assertEqual(previous, self.status())
        self.assertEqual(
            {p.name for p in (self.root / "first").iterdir()},
            {"archive", "snapshots", "backup-status.json"},
        )

    def test_refuse_invalid_settings_before_any_backup(self):
        original = self.config.read_text()
        for old, new in (
            (self.people["first"], self.people["second"]),
            ('directory = "second"', 'directory = "first"'),
            ('directory = "first"', 'directory = "../escape"'),
            ('directory = "first"', 'directory = "/absolute"'),
            ("minimum_free_gib = 1", "minimum_free_gib = 0"),
            ("minimum_free_gib = 1", "minimum_free_gib = true"),
            (str(self.root), "relative/path"),
            (str(self.root), "/"),
            (str(self.root), str(self.root) + "/../ImmichBackup"),
        ):
            with self.subTest(field=old, value=new):
                self.config.write_text(original.replace(old, new))
                with self.assertRaises(ValueError):
                    backup.read_settings(self.config, None)
        self.config.write_text(original)
        self.assertIn("No matching", self.invoke("--account", "unknown", expected=1))
        with patch.object(backup.shutil, "which", return_value=None):
            self.assertIn("missing from PATH", self.invoke(expected=1))
        self.read.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_check_exact_mount_and_minimum_free_space(self):
        job = backup.read_settings(self.config, None)
        with (
            patch.object(backup.subprocess, "run") as findmnt,
            patch.object(backup.shutil, "disk_usage") as disk,
        ):
            findmnt.return_value.stdout = self.volume + "\n"
            findmnt.return_value.returncode = 1
            disk.return_value.free = 2**30
            with self.assertRaisesRegex(ValueError, "filesystem"):
                backup.check_storage(job)
            self.assertEqual(
                findmnt.call_args.args[0],
                ["findmnt", "--noheadings", "--output", "UUID", "--mountpoint", str(self.base)],
            )
            findmnt.return_value.returncode = 0
            backup.check_storage(job)
            self.assertEqual(disk.call_args.args[0], self.root)
            disk.return_value.free -= 1
            with self.assertRaisesRegex(ValueError, "GiB"):
                backup.check_storage(job)
            backup.check_storage(job, space=False)
            self.root.rmdir()
            with self.assertRaisesRegex(ValueError, "existing backup directory"):
                backup.check_storage(job, space=False)
            self.assertFalse(self.root.exists())
            self.root.symlink_to(self.base)
            with self.assertRaisesRegex(ValueError, "existing backup directory"):
                backup.check_storage(job, space=False)

    def test_refuse_misbound_and_invalid_status(self):
        base = self.root / "first"
        base.mkdir()
        for version, owner in ((2, self.people["first"]), (1, self.people["second"])):
            (base / "backup-status.json").write_text(
                json.dumps({"schema_version": version, "account_id": owner})
            )
            self.assertIn("Unexpected backup status", self.invoke(expected=1))
        self.read.assert_not_called()

    def test_snapshot_and_export_interruptions_leave_prior_success(self):
        args = ("--account", "first")
        self.invoke(*args)
        previous = self.status()["last_success"]
        self.assertEqual(self.read.call_args.args[1], "/users/me")
        self.assertGreater(self.read.call_args.args[0].timeout, 0)
        for action, phase in (("take_snapshot", "snapshot"), ("archive", "archiving")):
            with patch.object(backup, action, side_effect=KeyboardInterrupt):
                self.invoke(*args, expected=130)
            state = self.status()
            self.assertEqual(state["last_success"], previous)
            self.assertEqual(state["last_attempt"]["status"], phase)
            self.assertEqual(
                datetime.fromisoformat(state["last_attempt"]["started_at"]).tzinfo, UTC
            )
        self.invoke(*args)
        self.assertNotEqual(self.status()["last_success"], previous)

    def test_storage_full_between_accounts_stops_export(self):
        def full_after_first(account, client, args, lock):
            backup.shutil.disk_usage.return_value.free = 0

        with patch.object(backup, "archive", side_effect=full_after_first) as archive:
            self.assertIn("GiB", self.invoke(expected=1))
        self.assertEqual(archive.call_count, 1)
        self.assertEqual(self.status()["last_attempt"]["status"], "success")
        self.assertEqual(self.status("second")["last_attempt"]["status"], "awaiting_archive")
        self.assertIsNone(self.status("second")["last_success"])
        self.assertIsNone(self.status("second")["last_verified"])

    def test_failed_account_never_verifies_stale_snapshot_or_blocks_next_account(self):
        self.invoke()
        previous = self.status()["last_success"]
        for failed_phase in ("snapshot", "archive"):
            with self.subTest(failed_phase=failed_phase):
                if failed_phase == "snapshot":
                    (self.base / "first.ini").rename(self.base / "unavailable.ini")
                else:
                    (self.base / "unavailable.ini").rename(self.base / "first.ini")
                    os.environ["FAIL"] = "first"
                output = self.invoke("--verify", expected=1)
                self.assertIn("1/2 accounts succeeded.", output)
                first = self.status()
                second = self.status("second")
                self.assertEqual(first["last_success"], previous)
                self.assertIsNone(first["last_verified"])
                self.assertNotIn("last_verification_attempt", first)
                self.assertEqual(first["last_attempt"]["status"], failed_phase + "_failed")
                self.assertEqual(
                    second["last_verified"]["snapshot"], second["last_success"]["snapshot"]
                )

    def test_defaults_and_explicit_selection(self):
        self.config.write_text(
            self.config.read_text()
            .replace("minimum_free_gib = 1", "")
            .replace('directory = "second"', 'directory = "Other-Album.2"')
        )
        job = backup.read_settings(self.config, "second")
        self.assertEqual(job.minimum_free_gib, 20)
        self.assertEqual(job.filesystem_uuid, self.volume)
        self.assertEqual(
            job.accounts,
            [
                backup.Account(
                    "second",
                    self.base / "second.ini",
                    self.root / "Other-Album.2",
                    self.people["second"],
                )
            ],
        )

    def test_symlinked_account_paths_are_never_followed(self):
        base = self.root / "first"
        base.mkdir()
        for name in ("snapshots", "archive", "backup-status.json"):
            with self.subTest(path=name):
                link = base / name
                link.symlink_to(self.base / "outside")
                self.assertIn("Unsafe backup path", self.invoke(expected=1))
                link.unlink()
        self.read.assert_not_called()

    def test_invalid_modes_fail_before_accessing_storage(self):
        for args in (
            [],
            ["--verify-only", "--refresh-sidecars"],
            ["--dry-run", "--verify"],
            ["--verify", "--verify-only"],
        ):
            argv = ["--config", str(self.config), *args] if args else []
            with (
                self.subTest(args=args),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as exc,
            ):
                backup.main(argv)
            self.assertEqual(exc.exception.code, 2)
        self.read.assert_not_called()

    def test_offline_check_works_below_download_free_space_limit(self):
        self.invoke("--account", "first")
        with patch.object(backup.shutil, "disk_usage") as disk:
            disk.return_value.free = 1024**2
            self.invoke("--account", "first", "--verify-only")
            self.read.reset_mock()
            self.assertIn("GiB", self.invoke("--account", "first", expected=1))
            self.read.assert_not_called()

    def test_private_log_appends_and_records_individual_export_errors(self):
        log = self.base / "backup.log"
        args = ("--log-file", str(log))
        self.invoke(*args, "--dry-run")
        before = log.read_text()
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        self.assertIn("Starting dry run", before)
        self.assertEqual(list(self.root.iterdir()), [])
        self.stub(
            "immich-archiver",
            """#!/bin/sh
test "$3" = "--verbose" || exit 2
echo 'downloaded success.jpg'
echo 'skipped (already present) old.jpg'
echo 'refreshed sidecar updated.jpg'
if [ "$IMMICH_API_KEY" = "private-first" ]; then
    echo "FAILED image with spaces.jpg: HTTP 503 ($IMMICH_API_KEY)" >&2
    echo 'Downloaded: 1, skipped: 1, failed: 1'
    exit 1
fi
echo 'Downloaded: 1, skipped: 1, failed: 0'
""",
        )
        output = self.invoke(*args, expected=1)
        content = log.read_text()
        self.assertTrue(content.startswith(before))
        self.assertNotIn("private-", content)
        for text in (content, output):
            self.assertIn("ERROR first: FAILED image with spaces.jpg: HTTP 503 ([REDACTED])", text)
            self.assertIn("ERROR first: immich-archiver exited with status 1", text)
            self.assertIn("INFO second: Downloaded: 1, skipped: 1, failed: 0", text)
            self.assertIn("ERROR backup: 1/2 accounts succeeded.", text)
            for name in ("success.jpg", "old.jpg", "updated.jpg"):
                self.assertNotIn(name, text)
        for line in content.splitlines():
            self.assertRegex(
                line, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ (INFO|ERROR) (backup|first|second): "
            )

    def test_progress_is_periodic_and_includes_all_actions(self):
        report = backup.Report()
        report.file = io.StringIO()
        report.account = "first"
        lines = [
            "downloaded a",
            "skipped (already present) b",
            "refreshed sidecar c",
            "FAILED d: timeout",
            "downloaded e",
            "downloaded f",
        ]
        with (
            patch.object(backup, "monotonic", side_effect=[0, 10, 30, 59, 60, 119, 120]),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            backup.archiver_output(lines, report, False)
        text = report.file.getvalue()
        self.assertEqual(text.count("Progress"), 2)
        self.assertIn("Progress 1 downloaded, 1 skipped, 1 refreshed, 1 failed", text)
        self.assertIn("Progress 3 downloaded, 1 skipped, 1 refreshed, 1 failed", text)

    def test_reject_unsafe_log_paths_before_contacting_source(self):
        public = self.base / "public.log"
        public.write_text("unchanged")
        public.chmod(0o644)
        private = self.base / "private.log"
        private.touch(mode=0o600)
        link = self.base / "link"
        link.symlink_to(private)
        for path in (public, link, self.root / "log", self.config, self.base / "second.ini"):
            with self.subTest(path=path):
                self.invoke("--account", "first", "--log-file", str(path), expected=1)
        self.assertEqual(public.read_text(), "unchanged")
        self.assertEqual(private.read_text(), "")
        self.assertEqual(list(self.root.iterdir()), [])
        self.read.assert_not_called()

    def test_log_records_storage_failure_interruption_and_verification(self):
        log = self.base / "backup.log"
        args = ("--account", "first", "--log-file", str(log))
        with patch.object(backup, "archive", side_effect=KeyboardInterrupt):
            self.invoke(*args, expected=130)
        self.invoke(*args, "--verify")
        self.stub("findmnt", "#!/bin/sh\nexit 1\n")
        self.invoke(*args, expected=1)
        text = log.read_text()
        self.assertIn("ERROR first: Interrupted", text)
        self.assertIn("INFO first: Snapshot saved", text)
        self.assertIn("INFO first: starting offline verification", text)
        self.assertIn("INFO first: 0 originals verified", text)
        self.assertIn("ERROR backup: Backup stopped: Expected filesystem", text)

    def test_persistent_log_failure_and_close_only_failure_release_lock(self):
        class BrokenLog(io.StringIO):
            def __init__(self, fail_flush):
                super().__init__()
                self.fail_flush = fail_flush

            def flush(self):
                if self.fail_flush and "taking snapshot" in self.getvalue():
                    raise OSError("log volume full")

            def close(self):
                super().close()
                raise OSError("log volume full")

        for fail_flush in (True, False):
            stream = BrokenLog(fail_flush)
            with (
                self.subTest(fail_flush=fail_flush),
                patch.object(backup, "open_log", return_value=stream),
            ):
                output = self.invoke("--account", "first", "--log-file", "test.log", expected=1)
                self.assertIn("log volume full", output)
                self.assertTrue(stream.closed)
                self.invoke("--account", "first", "--dry-run")
