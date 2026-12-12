"""Run explicitly with make test-e2e-single."""

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path

from helpers import Server, cli, run, wait_for

ORIGINAL = "2020-01-02T12:00:00.000Z"
MODIFIED = "2021-05-06T07:08:09.000Z"
CORRECTED = "2010-03-12T13:45:00.000Z"
NAMES = [
    "motion.mov",
    "live.jpg",
    "same.jpg",
    "same.jpg",
    "hidden.jpg",
    "archived.jpg",
    "date.jpg",
    "stack.jpg",
    "stack2.jpg",
    "loose.jpg",
]
ALBUMS = [
    ("Empty", "empty", []),
    ("Twins", "first", [1, 2, 3]),
    ("Twins", "second", [2, 5, 6, 7, 8]),
]


class SingleAccount(unittest.TestCase):
    def test_offline_recovery(self):
        for tool in ("docker", "ffmpeg", "immich-archiver"):
            self.assertIsNotNone(shutil.which(tool), f"Missing {tool}")
        self.work = Path(tempfile.mkdtemp(prefix="immich-e2e-"))
        shutil.copy(Path(__file__).with_name("docker-compose.yml"), self.work)
        cleanup = ExitStack()
        cleanup.callback(shutil.rmtree, self.work)
        try:
            source = Server(self.work, "source")
            cleanup.callback(source.compose, "down", "-v")
            source.start()
            self.seed(source)
            self.export(source)
            source.compose("stop")
            print("Source stopped. Checking archive offline.", flush=True)
            preview = self.restore()
            self.assertIn("Saved album covers deferred: 2", preview)
            self.assertIn("Saved asset stacks deferred: 1", preview)
            dest = Server(self.work, "destination")
            cleanup.callback(dest.compose, "down", "-v")
            dest.start()
            self.assertNotEqual(source.owner, dest.owner)
            self.assertIn("(10 uploaded)", self.restore(dest))
            before = self.verify(dest, "first")
            self.assertIn("(0 uploaded)", self.restore(dest))
            self.assertEqual(before, self.verify(dest, "repeat"))
        except BaseException:
            if os.environ.get("KEEP_FAILED") == "1":
                cleanup.pop_all()
                print(f"Retained failed test in {self.work}", flush=True)
            raise
        finally:
            cleanup.close()

    def seed(self, source):
        self.files = []
        self.ids = []
        for i, name in enumerate(NAMES):
            path = self.work / f"{i}-{name}"
            options = ["-frames:v", "1"] if name.endswith(".jpg") else ["-movflags", "+faststart"]
            run(
                self.work,
                "ffmpeg",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=320x240:duration=1",
                "-vf",
                f"hue=h={32 * i}",
                *options,
                path,
            )
            self.files.append(path.read_bytes())
            fields = dict(
                deviceAssetId=str(i),
                deviceId="trial",
                fileCreatedAt=ORIGINAL,
                fileModifiedAt=MODIFIED,
            )
            if i == 1:
                fields["livePhotoVideoId"] = self.ids[0]
            if i in (4, 5):
                fields["visibility"] = "hidden" if i == 4 else "archive"
            result = source.api("assets", fields, file=(name, self.files[i]))
            self.assertEqual(result["status"], "created")
            self.ids.append(result["id"])
        self.by_hash = {
            hashlib.sha1(content).hexdigest(): i for i, content in enumerate(self.files)
        }
        self.assertEqual(len(self.by_hash), len(NAMES))
        for title, description, members in ALBUMS:
            album = source.api(
                "albums",
                dict(
                    albumName=title,
                    description=description,
                    assetIds=[self.ids[i] for i in members],
                ),
            )
            if members:
                source.api(
                    "albums/" + album["id"],
                    dict(albumThumbnailAssetId=self.ids[members[-1]]),
                    "PATCH",
                )
        stack = source.api("stacks", dict(assetIds=self.ids[7:9]))
        self.primary = stack["primaryAssetId"]

    def export(self, source):
        self.archive = self.work / "archive"
        run(
            self.work,
            "immich-archiver",
            "--dir",
            self.archive,
            extra={"IMMICH_URL": source.url, "IMMICH_API_KEY": source.key},
        )
        sidecars = {
            a["id"]: a for a in (json.loads(p.read_text()) for p in self.archive.rglob("*.json"))
        }
        self.assertEqual(set(sidecars), set(self.ids))
        self.modified = [sidecars[asset_id]["fileModifiedAt"] for asset_id in self.ids]
        self.assertEqual(self.modified, [MODIFIED] * len(NAMES))
        self.assertFalse(sidecars[self.ids[2]]["isFavorite"])
        self.assertEqual(sidecars[self.ids[6]]["fileCreatedAt"], ORIGINAL)
        source.api("assets/" + self.ids[2], dict(isFavorite=True), "PUT")
        date_path = "assets/" + self.ids[6]
        source.api(date_path, dict(dateTimeOriginal=CORRECTED), "PUT")
        wait_for(
            lambda: source.api(date_path)["fileCreatedAt"] == CORRECTED, "corrected capture date"
        )
        self.snapshot, data = source.snapshot("backup")
        assets = {a["id"]: a for a in data["assets"]}
        self.assertEqual(set(assets), set(self.ids))
        self.assertTrue(assets[self.ids[2]]["is_favorite"])
        self.assertEqual(assets[self.ids[6]]["file_created_at"], CORRECTED)
        self.assertEqual(assets[self.ids[1]]["live_photo_video_id"], self.ids[0])
        self.assertCountEqual(
            [(a["description"], a["cover_asset_id"]) for a in data["albums"]],
            [
                (description, self.ids[members[-1]] if members else None)
                for _, description, members in ALBUMS
            ],
        )
        self.check_snapshot_albums(data, self.ids)
        (stack,) = data["stacks"]
        self.assertEqual(stack["primary_asset_id"], self.primary)
        self.assertCountEqual(stack["asset_ids"], self.ids[7:9])

    def check_snapshot_albums(self, data, ids):
        self.assertCountEqual(
            [(a["name"], a["description"], sorted(a["asset_ids"])) for a in data["albums"]],
            [
                (title, description, sorted(ids[i] for i in members))
                for title, description, members in ALBUMS
            ],
        )

    def restore(self, dest=None):
        args = ["--archive", self.archive, "--snapshot", self.snapshot]
        if dest:
            args.extend(
                ["--apply", "--config", dest.config, "--state", self.work / "restore.sqlite"]
            )
        return cli(self.work, "immich-restore", *args)

    def verify(self, dest, label):
        _, data = dest.snapshot(label)
        assets = data["assets"]
        self.assertCountEqual([a["checksum"] for a in assets], list(self.by_hash))
        ids = {self.by_hash[a["checksum"]]: a["id"] for a in assets}
        self.check_snapshot_albums(data, ids)
        for i, name in enumerate(NAMES):
            path = "assets/" + ids[i]
            a = dest.api(path)
            self.assertEqual(a["ownerId"], dest.owner)
            self.assertEqual(a["originalFileName"], name)
            self.assertEqual(
                a["visibility"], {0: "hidden", 4: "hidden", 5: "archive"}.get(i, "timeline")
            )
            self.assertIs(a["isFavorite"], i == 2)
            self.assertFalse(a["isTrashed"])
            self.assertEqual(a.get("livePhotoVideoId"), ids[0] if i == 1 else None)
            self.assertEqual(a["fileCreatedAt"], CORRECTED if i == 6 else ORIGINAL)
            self.assertEqual(a["fileModifiedAt"], self.modified[i], name)
            content = dest.api(path + "/original", raw=True)
            self.assertEqual(content, self.files[i], name)
            if label == "first":
                file = self.work / f"restored-{i}-{name}"
                file.write_bytes(content)
                run(self.work, "ffmpeg", "-v", "error", "-xerror", "-i", file, "-f", "null", "-")
        albums = dest.api("albums")
        self.assertCountEqual([a["description"] for a in albums], [d for _, d, _ in ALBUMS])
        album_ids = {a["description"]: a["id"] for a in albums}
        for title, description, members in ALBUMS:
            album = dest.api("albums/" + album_ids[description])
            self.assertEqual(album["albumName"], title)
            owners = [u["user"]["id"] for u in album["albumUsers"] if u["role"] == "owner"]
            self.assertEqual(owners, [dest.owner])
            # Album details omit members in v3.4.2. The fixture fits on one page.
            page = dest.api(
                "search/metadata",
                {
                    "filter": {
                        "albumIds": {"any": [album["id"]]},
                        "visibility": {"in": ["timeline", "archive", "hidden"]},
                    },
                    "size": 100,
                    "withStacked": True,
                },
            )["assets"]
            self.assertIsNone(page["nextCursor"])
            self.assertCountEqual([a["id"] for a in page["items"]], [ids[i] for i in members])
        return ids, album_ids


if __name__ == "__main__":
    unittest.main()
