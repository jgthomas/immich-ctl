"""Run explicitly with make test-e2e-single."""

import hashlib
import json
import unittest
from datetime import datetime

from helpers import cli, run, trial, wait_for
from PIL import Image, TiffImagePlugin

ORIGINAL = "2020-01-02T12:00:00.000Z"
MODIFIED = "2021-05-06T07:08:09.000Z"
CORRECTED = "2010-03-12T13:45:00.000Z"
EMBEDDED = "2018-07-14T08:30:00.000Z"
CAMERA = "camera.jpg"
UNDATED = "date.jpg"
NAMES = [
    "motion.mov",
    "live.jpg",
    "same.jpg",
    "same.jpg",
    "hidden.jpg",
    "archived.jpg",
    UNDATED,
    "stack.jpg",
    "stack2.jpg",
    "loose.jpg",
    CAMERA,
]
ALBUMS = [
    ("Empty", "empty", []),
    ("Twins", "first", [1, 2, 3]),
    ("Twins", "second", [2, 5, 6, 7, 8]),
]


def add_camera_exif(path):
    # Local time 10:30 at UTC+02:00, 51°30′ north and 0°06′ west.
    with Image.open(path) as image:
        exif = Image.Exif()
        exif[34665] = {36867: "2018:07:14 10:30:00", 36881: "+02:00"}
        rational = TiffImagePlugin.IFDRational
        exif[34853] = {
            1: "N",
            2: tuple(map(rational, (51, 30, 0))),
            3: "W",
            4: tuple(map(rational, (0, 6, 0))),
        }
        image.load()
        image.save(path, exif=exif)


class SingleAccount(unittest.TestCase):
    def test_offline_recovery(self):
        with trial() as (self.work, start):
            source = start("source")
            self.seed(source)
            self.export(source)
            source.compose("stop")
            print("Source stopped. Checking archive offline.", flush=True)
            preview = self.restore()
            self.assertIn("2 saved album covers", preview)
            self.assertIn("1 complete asset stacks", preview)
            dest = start("destination")
            self.assertNotEqual(source.owner, dest.owner)
            self.assertIn(f"({len(NAMES)} uploaded)", self.restore(dest))
            before = self.verify(dest, "first")
            self.assertIn("(0 uploaded)", self.restore(dest))
            self.assertEqual(before, self.verify(dest, "repeat"))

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
            if name == CAMERA:
                add_camera_exif(path)
            elif name == UNDATED:
                with Image.open(path) as image:
                    self.assertFalse(image.getexif())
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

    def check_dates(self, server, ids, *, restored):
        for name in (CAMERA, UNDATED):
            path = "assets/" + ids[NAMES.index(name)]
            # Wait for extraction even when the upload timestamp already matches.
            wait_for(
                lambda path=path: (
                    (server.api(path).get("exifInfo") or {}).get("exifImageWidth") == 320
                ),
                f"{name} metadata extraction",
            )
            asset = server.api(path)
            exif = asset["exifInfo"]
            if name == CAMERA:
                self.assertEqual(asset["fileCreatedAt"], EMBEDDED)
                self.assertEqual(
                    datetime.fromisoformat(exif["dateTimeOriginal"]),
                    datetime.fromisoformat(EMBEDDED),
                )
                self.assertAlmostEqual(exif["latitude"], 51.5, places=5)
                self.assertAlmostEqual(exif["longitude"], -0.1, places=5)
            else:
                self.assertEqual(asset["fileCreatedAt"], CORRECTED if restored else ORIGINAL)
                self.assertIsNone(exif.get("latitude"))
                self.assertIsNone(exif.get("longitude"))

    def export(self, source):
        self.check_dates(source, self.ids, restored=False)
        camera = self.ids[NAMES.index(CAMERA)]
        undated = self.ids[NAMES.index(UNDATED)]
        self.archive = self.work / "archive"
        source.archive(self.archive)
        sidecars = {
            a["id"]: a for a in (json.loads(p.read_text()) for p in self.archive.rglob("*.json"))
        }
        self.assertEqual(set(sidecars), set(self.ids))
        self.modified = [sidecars[asset_id]["fileModifiedAt"] for asset_id in self.ids]
        self.assertEqual(self.modified, [MODIFIED] * len(NAMES))
        self.assertFalse(sidecars[self.ids[2]]["isFavorite"])
        self.assertEqual(sidecars[undated]["fileCreatedAt"], ORIGINAL)
        self.assertEqual(sidecars[camera]["fileCreatedAt"], EMBEDDED)
        # Make the supplied upload date conflict with the camera timestamp.
        camera_path = "assets/" + camera
        source.api(
            camera_path, dict(dateTimeOriginal=CORRECTED, latitude=48.8584, longitude=2.2945), "PUT"
        )
        wait_for(
            lambda: source.api(camera_path)["fileCreatedAt"] == CORRECTED, "camera date override"
        )
        self.assertAlmostEqual(source.api(camera_path)["exifInfo"]["latitude"], 48.8584, places=5)
        source.api("assets/" + self.ids[2], dict(isFavorite=True), "PUT")
        date_path = "assets/" + undated
        source.api(date_path, dict(dateTimeOriginal=CORRECTED), "PUT")
        wait_for(
            lambda: source.api(date_path)["fileCreatedAt"] == CORRECTED, "corrected capture date"
        )
        self.snapshot, data = source.snapshot("backup")
        assets = {a["id"]: a for a in data["assets"]}
        self.assertEqual(set(assets), set(self.ids))
        self.assertTrue(assets[self.ids[2]]["is_favorite"])
        self.assertEqual(assets[camera]["file_created_at"], CORRECTED)
        self.assertEqual(assets[undated]["file_created_at"], CORRECTED)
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
        self.check_dates(dest, ids, restored=True)
        self.check_snapshot_albums(data, ids)
        (stack,) = data["stacks"]
        self.assertEqual(stack["primary_asset_id"], ids[self.ids.index(self.primary)])
        self.assertCountEqual(stack["asset_ids"], [ids[7], ids[8]])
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
            if name not in (CAMERA, UNDATED):
                self.assertEqual(a["fileCreatedAt"], ORIGINAL, name)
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
            self.assertEqual(album["albumThumbnailAssetId"], ids[members[-1]] if members else None)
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
        return ids, album_ids, stack["id"]


if __name__ == "__main__":
    unittest.main()
