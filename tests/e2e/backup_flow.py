"""Exercise the backup coordinator against disposable Immich servers."""

import io
import json
import os
import shlex
import shutil
import signal
import sys
import unittest
from uuid import uuid4

from helpers import ROOT, cli, run, trial
from PIL import Image


class Backup(unittest.TestCase):
    def setup_volume(self, work, accounts):
        self.work = work
        self.root = work / "ImmichBackup"
        self.root.mkdir()
        self.config = work / "backup.toml"
        volume = uuid4()
        # Only the UUID lookup is simulated. No host mount or production config is used.
        probe = work / "findmnt"
        probe.write_text(f'#!/bin/sh\ntest "$5" = "$HOME" || exit 1\necho {volume}\n')
        probe.chmod(0o700)
        with self.config.open("w") as stream:
            stream.write(
                f'[backup]\nroot = "{self.root}"\nfilesystem_uuid = "{volume}"\nminimum_free_gib = 1\n'
            )
            for name, account in accounts.items():
                stream.write(
                    f'[accounts.{name}]\ndirectory = "{name}"\nconfig = "{account.config.name}"\nuser_id = "{account.owner}"\n'
                )
        self.media = {}

    def backup(self, *args, expected=0):
        return run(
            self.work,
            sys.executable,
            ROOT / "backup/immich-backup",
            "--config",
            self.config,
            *args,
            extra={"PATH": f"{self.work}:{os.environ['PATH']}"},
            expected=expected,
        )

    def upload(self, account, i):
        buf = io.BytesIO()
        Image.new("RGB", (32, 32), (i % 256, i // 256, 127)).save(buf, "PNG")
        content = buf.getvalue()
        stamp = "2023-02-01T00:00:00.000Z"
        fields = dict(
            deviceAssetId=str(i), deviceId="backup", fileCreatedAt=stamp, fileModifiedAt=stamp
        )
        result = account.api("assets", fields, file=(f"test-{i}.png", content))
        self.assertEqual(result["status"], "created")
        self.media[result["id"]] = content
        return result["id"]

    def status(self, name):
        return json.loads((self.root / name / "backup-status.json").read_text())

    def inventory(self, name):
        paths = {}
        for path in (self.root / name / "archive").rglob("*.json"):
            identity = json.loads(path.read_text())["id"]
            self.assertNotIn(identity, paths)
            self.assertEqual(path.with_suffix("").read_bytes(), self.media[identity])
            paths[identity] = path
        return paths

    def test_incremental_recovery(self):
        with trial() as (work, start):
            first = start("first")
            second = first.add_user("second")
            self.setup_volume(work, {"first": first, "second": second})
            keep, removed = self.upload(first, 1), self.upload(first, 2)
            other = self.upload(second, 3)
            album = first.api("albums", dict(albumName="Trip", assetIds=[keep]))
            log = work / "backup.log"
            self.backup("--dry-run", "--log-file", log)
            self.assertEqual(list(self.root.iterdir()), [])
            self.backup("--verify", "--log-file", log)
            messages = log.read_text()
            for account in (first, second):
                if account.key in messages:
                    self.fail("API key in backup log")
            self.assertIn("first: Would download: 2", messages)
            self.assertIn("second: Downloaded: 1", messages)
            self.assertIn("first: 2 originals verified", messages)
            self.assertNotIn("test-1.png", messages)
            initial = self.status("first")["last_success"]
            paths = self.inventory("first")
            self.assertEqual(set(paths), {keep, removed})
            self.assertEqual(set(self.inventory("second")), {other})
            mtimes = {
                p: p.stat().st_mtime_ns
                for p in [*paths.values(), *(f.with_suffix("") for f in paths.values())]
            }
            self.backup()
            self.assertEqual(mtimes, {p: p.stat().st_mtime_ns for p in mtimes})
            self.assertTrue((self.root / "first" / initial["snapshot"]).is_file())
            previous = self.status("first")["last_success"]
            added = self.upload(first, 4)
            first.api("assets/" + keep, dict(isFavorite=True), "PUT")
            first.api("assets", dict(ids=[removed], force=False), "DELETE")
            first.api("albums/" + album["id"] + "/assets", dict(ids=[added]), "PUT")

            # Lose the coordinator after the real archiver finishes, before status publication.
            wrapper = work / "immich-archiver"
            wrapper.write_text(
                "#!/bin/sh\nset -e\n"
                + shlex.quote(shutil.which("immich-archiver"))
                + ' "$@"\nkill -KILL "$PPID"\n'
            )
            wrapper.chmod(0o700)
            self.backup("--account", "first", expected=-signal.SIGKILL)
            wrapper.unlink()
            self.assertEqual(self.status("first")["last_success"], previous)
            self.assertEqual(self.status("first")["last_attempt"]["status"], "archiving")
            self.assertEqual(set(self.inventory("first")), {keep, removed, added})
            self.backup("--account", "first")
            self.assertFalse(json.loads(paths[keep].read_text())["isFavorite"])
            self.backup("--account", "first", "--refresh-sidecars")
            self.assertTrue(json.loads(paths[keep].read_text())["isFavorite"])
            self.assertEqual(set(self.inventory("first")), {keep, removed, added})
            print(
                "Verified incremental export, interrupted run, manual refresh and retained trash",
                flush=True,
            )

            first.compose("stop")
            first.config.unlink()
            second.config.unlink()
            self.backup("--verify-only")
            dest = start("recovered")
            for label, account, expected in [
                ("first", dest, {keep, added}),
                ("second", dest.add_user("other"), {other}),
            ]:
                base = self.root / label
                status = self.status(label)
                self.assertEqual(
                    status["last_verified"]["snapshot"], status["last_success"]["snapshot"]
                )
                args = [
                    "restore/immich-restore",
                    "--archive",
                    base / "archive",
                    "--snapshot",
                    base / status["last_success"]["snapshot"],
                    "--apply",
                    "--config",
                    account.config,
                    "--state",
                    work / f"{label}.sqlite",
                ]
                self.assertIn(f"({len(expected)} uploaded)", cli(work, *args))
                self.assertIn("(0 uploaded)", cli(work, *args))
                _, data = account.snapshot(label + "-check")
                originals = {}
                for asset in data["assets"]:
                    self.assertEqual(asset["owner_id"], account.owner)
                    originals[asset["id"]] = account.api(
                        "assets/" + asset["id"] + "/original", raw=True
                    )
                    self.assertEqual(
                        asset["is_favorite"], originals[asset["id"]] == self.media[keep]
                    )
                self.assertCountEqual(originals.values(), [self.media[i] for i in expected])
                if label == "first":
                    (trip,) = data["albums"]
                    self.assertEqual(trip["name"], "Trip")
                    self.assertEqual(set(trip["asset_ids"]), set(originals))
                else:
                    self.assertEqual(data["albums"], [])

    def test_pagination(self):
        with trial() as (work, start):
            source = start("pages")
            self.setup_volume(work, {"large": source})
            for i in range(1001):
                self.upload(source, i)
                if (i + 1) % 250 == 0:
                    print(f"Uploaded {i + 1} synthetic PNGs", flush=True)
            page = source.api(
                "search/metadata",
                dict(page=1, size=1000, withExif=True, withPeople=True, withDeleted=False),
            )["assets"]
            print(
                f"Legacy request returned {len(page['items'])} assets, nextPage={page.get('nextPage')}, nextCursor present={bool(page.get('nextCursor'))}",
                flush=True,
            )
            self.backup("--verify")
            self.assertEqual(set(self.inventory("large")), set(self.media))
            verified = self.status("large")["last_verified"]["snapshot"]
            data = json.loads((self.root / "large" / verified).read_text())
            self.assertEqual({asset["id"] for asset in data["assets"]}, set(self.media))
            print("Verified all 1,001 originals and snapshot IDs", flush=True)


if __name__ == "__main__":
    unittest.main()
