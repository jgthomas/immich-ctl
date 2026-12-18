"""Verify independent recovery of three accounts before shared album reconciliation."""

import hashlib
import json
import sqlite3
import sys
import unittest
from contextlib import closing

from helpers import ROOT, cli, run, trial

COUNTS = {"A": 10, "B": 8, "C": 6}
TRASH_ALBUMS = {"private-a", "family", "empty"}
# Unique descriptions identify the two albums called Memories.
# Each asset label starts with its owner's account.
ALBUMS = [
    ("Private A", "private-a", "A", {}, ["A0", "A1"]),
    ("Private B", "private-b", "B", {}, ["B0", "B1"]),
    ("Private C", "private-c", "C", {}, ["C0", "C1"]),
    ("Family", "family", "A", {"B": "editor"}, ["A2", "B2"]),
    ("Holiday", "holiday", "B", {"A": "editor", "C": "viewer"}, ["A3", "B3", "C3"]),
    ("Shared collection", "collection", "C", {"A": "viewer"}, ["C2"]),
    ("Shared empty", "empty", "A", {"B": "viewer", "C": "viewer"}, []),
    ("Memories", "memories-a", "A", {"C": "viewer"}, ["A2", "C3"]),
    ("Memories", "memories-b", "B", {"C": "viewer"}, ["B2", "C4"]),
]


class MultiAccount(unittest.TestCase):
    def test_independent_recovery(self):
        with trial() as (self.work, start):
            source = start("multi")
            self.users = {"A": source, "B": source.add_user("b"), "C": source.add_user("c")}
            self.assertEqual(len({u.owner for u in self.users.values()}), 3)
            self.seed()
            self.share()
            for desc in TRASH_ALBUMS:
                self.add(source, "albums/" + self.album_ids[desc], "A10")
            source.api("assets", dict(ids=[self.ids["A10"]], force=False), "DELETE")
            exports = {}
            for name, user in self.users.items():
                archive = self.work / name / "archive"
                archive.mkdir(parents=True)
                user.archive(archive)
                path, data = user.snapshot(f"{name}/snapshot")
                self.check_export(name, archive, data)
                exports[name] = (archive, path)
            source.compose("stop")
            for name, (archive, path) in exports.items():
                preview = cli(
                    self.work, "restore/immich-restore", "--archive", archive, "--snapshot", path
                )
                self.assertIn(f"{COUNTS[name]} checksum-verified originals", preview)
                for title, desc, owner, _, members in ALBUMS:
                    identity = self.album_ids[desc]
                    lines = [line for line in preview.splitlines() if identity in line]
                    if name != owner:
                        self.assertEqual(lines, [])
                        continue
                    if desc in TRASH_ALBUMS:
                        self.assertIn("Excluded 1 trashed album member", " ".join(lines))
                        lines = [line for line in lines if not line.startswith("Note:")]
                    self.assertEqual(len(lines), 1, preview)
                    foreign = [m for m in members if m[0] != owner]
                    if foreign:
                        self.assertIn("Deferred: Album", lines[0])
                        for label in foreign:
                            self.assertIn(
                                f"{self.ids[label]} from account {self.users[label[0]].owner}",
                                lines[0],
                            )
                    else:
                        self.assertIn(f"{title!r} ({identity}): {len(members)} members", lines[0])
                print(f"{name}: {COUNTS[name]} originals verified offline", flush=True)

            dest = start("destination")
            users = {
                "A": dest,
                "B": dest.add_user("restored-b", with_read_key=True),
                "C": dest.add_user("restored-c", with_read_key=True),
            }
            owners = {u.owner for u in users.values()}
            self.assertEqual(len(owners), 3)
            self.assertTrue(owners.isdisjoint(u.owner for u in self.users.values()))
            first = self.restore_pass(users, exports, "first")
            self.assertEqual(first, self.restore_pass(users, exports, "repeat"))

            config = self.work / "recovery.toml"
            config.write_text(
                "".join(
                    f'[accounts.{name}]\nsnapshot = "{path.relative_to(self.work)}"\nstate = "{name}/restore.sqlite"\ndestination = "{users[name].config.name}"\n'
                    for name, (_, path) in exports.items()
                )
            )
            resolved = {old: new for rows in first.values() for _, old, new in rows}
            # A selected run must leave all other deferred albums uncreated and private
            # albums unshared. A later full run can reuse the same shared state.
            partial = cli(
                self.work,
                "restore/immich-restore-shared",
                "--config",
                config,
                "--apply",
                "--state",
                self.work / "shared.sqlite",
                "--album-id",
                self.album_ids["family"],
                "--album-id",
                self.album_ids["empty"],
            )
            self.assertEqual(partial.count("Verified shared album"), 2, partial)
            for label, user in users.items():
                visible = {a["description"] for a in user.api("albums")}
                expected = {"private-" + label.lower(), "empty"}
                expected.add("collection" if label == "C" else "family")
                self.assertEqual(visible, expected)
            self.interruptions(users, config, resolved)
            previous = None
            for stage in ("shared", "resumed"):
                output = cli(
                    self.work,
                    "restore/immich-restore-shared",
                    "--config",
                    config,
                    "--apply",
                    "--state",
                    self.work / "shared.sqlite",
                    *(["--allow-temporary-editor"] if stage == "shared" else []),
                )
                self.assertEqual(output.count("Verified shared album"), 6, output)
                self.check_grants()
                current = self.check_shared(users, resolved, stage)
                if previous:
                    self.assertEqual(current, previous)
                previous = current
            dest.compose("stop")
            plan = cli(
                self.work, "restore/immich-restore-shared", "--config", config, "--show-mappings"
            )
            self.assertEqual(plan.count("Excluded 1 trashed album member"), 2, plan)
            self.assertEqual(plan.count("  Create as "), 4, plan)
            self.assertEqual(plan.count("  Reuse "), 2, plan)
            self.assertEqual(plan.count("temporary editor needed"), 3, plan)
            resolved = {old: new for rows in first.values() for _, old, new in rows}
            for _, desc, owner, roles, members in ALBUMS:
                identity = self.album_ids[desc]
                self.assertEqual(plan.count(identity), int(bool(roles)), plan)
                if roles:
                    section = plan.split(f"({identity})\n")[1].split("\nAlbum ")[0]
                    action = f"Reuse {resolved[identity]}" if identity in resolved else "Create"
                    self.assertIn(f"{action} as {owner}", section)
                    self.assertCountEqual(
                        [line.strip() for line in section.splitlines() if " -> " in line],
                        [f"{self.ids[m]} -> {resolved[self.ids[m]]}" for m in members],
                    )

    def check_grants(self, target=None, owner=None, viewer=None):
        state = self.work / "shared.sqlite"
        with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as db:
            rows = list(
                db.execute(
                    "SELECT kind, source, destination FROM restore_ids WHERE kind IN ('temporary', 'temporary-owner') ORDER BY kind"
                )
            )
        if target is None:
            self.assertEqual(rows, [])
            return
        grant, context = rows
        self.assertEqual(grant, ("temporary", target, viewer.owner))
        self.assertEqual(context[:2], ("temporary-owner", target))
        self.assertEqual(
            json.loads(context[2]), ["B", owner.url + "/api", owner.owner, viewer.owner]
        )

    def interruptions(self, users, config, resolved):
        owner, viewer = users["B"], users["C"]
        state = self.work / "shared.sqlite"
        base = ["--config", config, "--apply", "--state", state, "--album-id"]
        holiday = [*base, self.album_ids["holiday"], "--allow-temporary-editor"]
        command = "restore/immich-restore-shared"

        def crash(point, *args):
            run(
                self.work,
                sys.executable,
                ROOT / "tests/e2e/interrupt_shared.py",
                point,
                *args,
                expected=86,
            )
            print(f"Interrupted shared restore at {point}", flush=True)

        def refused(message, *args):
            error = run(self.work, sys.executable, ROOT / command, *args, expected=1)
            self.assertIn(message, error)
            self.assertNotIn("Traceback", error)

        def albums(desc):
            return [a["id"] for a in owner.api("albums") if a["description"] == desc]

        def roles(target):
            album = owner.api("albums/" + target)
            return {u["user"]["id"]: u["role"] for u in album["albumUsers"]}

        def members(target, stage):
            _, snapshot = owner.snapshot(f"B/{stage}")
            (album,) = [a for a in snapshot["albums"] if a["id"] == target]
            return album["asset_ids"]

        # The same journal entry can represent either outcome of a lost POST.
        memories = self.album_ids["memories-b"]
        retry = [*base, memories, "--allow-temporary-editor"]
        crash("before-create", *retry)
        refused("Creation outcome unknown", *retry)
        self.assertEqual(albums("memories-b"), [])
        crash("demoted", *retry, "--retry-pending-album", memories)
        (target,) = albums("memories-b")
        self.assertIn(resolved[self.ids["C4"]], members(target, "demoted"))
        self.assertEqual(roles(target)[viewer.owner], "viewer")
        self.check_grants(target, owner, viewer)
        refused(f"--confirm-viewer {target} {viewer.owner}", *base, memories)
        self.check_grants(target, owner, viewer)
        cli(self.work, command, *base, memories, "--confirm-viewer", target, viewer.owner)
        self.check_grants()
        cli(self.work, command, *base, memories)
        self.assertEqual(albums("memories-b"), [target])
        self.assertEqual(roles(target)[viewer.owner], "viewer")
        self.check_grants()

        crash("created", *holiday)
        (target,) = albums("holiday")
        refused("Creation outcome unknown", *holiday)
        self.assertEqual(albums("holiday"), [target])
        self.assertEqual(roles(target), {owner.owner: "owner"})
        self.assertEqual(members(target, "created"), [])
        crash("promoted", *holiday, "--adopt-album", target)
        self.assertEqual(roles(target)[viewer.owner], "editor")
        self.check_grants(target, owner, viewer)

        # Emergency recovery has only the owner's credentials and shared journal.
        for file in (viewer.config, self.work / "C/restore.sqlite", config):
            file.rename(file.with_suffix(".held"))
        cli(self.work, command, "--apply", "--state", state, "--recover-viewer", owner.config)
        self.assertEqual(roles(target)[viewer.owner], "viewer")
        self.check_grants()
        for file in (viewer.config, self.work / "C/restore.sqlite", config):
            file.with_suffix(".held").rename(file)

        # Deny promotion first, then deny the asset write after a successful promotion.
        for account in (owner, viewer):
            original = account.config.read_text()
            account.config.write_text(original.replace(account.key, account.read_key))
            try:
                refused("Immich denied the album operation (HTTP 403)", *holiday)
            finally:
                account.config.write_text(original)
            self.assertEqual(roles(target)[viewer.owner], "viewer")
            self.check_grants()
        self.assertNotIn(resolved[self.ids["C3"]], members(target, "rejected"))

        # A recorded promotion with no observed role change still needs confirmation.
        crash("before-promotion", *holiday)
        refused(f"--confirm-viewer {target} {viewer.owner}", *holiday)
        self.assertEqual(roles(target)[viewer.owner], "viewer")
        self.check_grants(target, owner, viewer)
        cli(
            self.work,
            command,
            *base,
            self.album_ids["holiday"],
            "--confirm-viewer",
            target,
            viewer.owner,
        )
        self.check_grants()
        self.assertEqual(roles(target)[viewer.owner], "viewer")

        crash("contributed", *holiday)
        self.assertEqual(roles(target)[viewer.owner], "editor")
        self.check_grants(target, owner, viewer)
        self.assertIn(resolved[self.ids["C3"]], members(target, "contributed"))
        # No second promotion should be necessary after the contribution committed.
        cli(self.work, command, *base, self.album_ids["holiday"])
        self.assertEqual(roles(target)[viewer.owner], "viewer")
        self.check_grants()
        self.assertEqual(albums("holiday"), [target])

    def check_shared(self, users, resolved, stage):
        albums = {}
        for name, user in users.items():
            _, data = user.snapshot(f"{name}/{stage}")
            expected = []
            for title, desc, owner, roles, members in ALBUMS:
                if name != owner and name not in roles:
                    continue
                expected.append(desc)
                (album,) = [row for row in data["albums"] if row["description"] == desc]
                self.assertEqual(album["name"], title)
                self.assertEqual(
                    album["cover_asset_id"], resolved[self.ids[members[-1]]] if members else None
                )
                self.assertEqual(albums.setdefault(desc, album["id"]), album["id"])
                if self.album_ids[desc] in resolved:
                    self.assertEqual(album["id"], resolved[self.album_ids[desc]])
                self.assertCountEqual(album["asset_ids"], [resolved[self.ids[m]] for m in members])
                self.assertCountEqual(
                    album["users"],
                    [
                        dict(user_id=users[label].owner, role=role)
                        for label, role in {owner: "owner", **roles}.items()
                    ],
                )
            self.assertCountEqual([row["description"] for row in data["albums"]], expected)
        self.assertEqual(len(set(albums.values())), len(ALBUMS))
        return albums

    def restore_pass(self, users, exports, stage):
        for name, user in users.items():
            archive, path = exports[name]
            output = cli(
                self.work,
                "restore/immich-restore",
                "--archive",
                archive,
                "--snapshot",
                path,
                "--apply",
                "--config",
                user.config,
                "--state",
                self.work / name / "restore.sqlite",
            )
            count = COUNTS[name] if stage == "first" else 0
            self.assertIn(
                f"Verified {COUNTS[name]} destination originals ({count} uploaded)", output
            )
            print(f"{name}: {stage} pass, {count} uploaded", flush=True)

        # Verify after all three writes so a later account cannot silently change an earlier one.
        mappings = {}
        for name, user in users.items():
            _, data = user.snapshot(f"{name}/{stage}")
            self.assertEqual(data["account_id"], user.owner)
            expected = {f"photo-{i}.jpg": f"{name}{i}" for i in range(COUNTS[name])}
            self.assertCountEqual([a["original_filename"] for a in data["assets"]], list(expected))
            ids = {}
            for asset in data["assets"]:
                label = expected[asset["original_filename"]]
                ids[label] = asset["id"]
                path = "assets/" + asset["id"]
                self.assertEqual(user.api(path)["ownerId"], user.owner)
                self.assertEqual(
                    user.api(path + "/original", raw=True), self.originals[label], label
                )
            ready = {
                desc: (title, members)
                for title, desc, owner, _, members in ALBUMS
                if owner == name and all(m[0] == name for m in members)
            }
            self.assertCountEqual([a["description"] for a in data["albums"]], list(ready))
            rows = [("asset", self.ids[label], identity) for label, identity in ids.items()]
            for album in data["albums"]:
                desc = album["description"]
                title, members = ready[desc]
                self.assertEqual(album["name"], title)
                self.assertEqual(album["users"], [dict(user_id=user.owner, role="owner")])
                self.assertCountEqual(album["asset_ids"], [ids[m] for m in members])
                rows.append(("album", self.album_ids[desc], album["id"]))
            state = self.work / name / "restore.sqlite"
            with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as db:
                self.assertCountEqual(
                    db.execute(
                        "SELECT kind, source, destination FROM restore_ids WHERE kind IN ('asset','album')"
                    ),
                    rows,
                )
            mappings[name] = sorted(rows)
        # Equal bytes in different accounts must still have independent destination IDs.
        destinations = [
            dest for rows in mappings.values() for kind, _, dest in rows if kind == "asset"
        ]
        self.assertEqual(len(set(destinations)), sum(COUNTS.values()))
        return mappings

    def seed(self):
        self.ids = {}
        self.originals = {}
        date = "2020-01-02T12:00:00.000Z"
        for name, user in self.users.items():
            for index in range(COUNTS[name] + int(name == "A")):
                label = f"{name}{index}"
                # All three accounts own the same bytes at index zero.
                if index == 0 and name != "A":
                    content = self.originals["A0"]
                else:
                    file = self.work / f"{label}.jpg"
                    run(
                        self.work,
                        "ffmpeg",
                        "-v",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        "testsrc2=size=160x120",
                        "-vf",
                        f"hue=h={len(self.ids) * 13}",
                        "-frames:v",
                        "1",
                        file,
                    )
                    content = file.read_bytes()
                result = user.api(
                    "assets",
                    dict(
                        deviceId="trial",
                        deviceAssetId=label,
                        fileCreatedAt=date,
                        fileModifiedAt=date,
                    ),
                    file=(f"photo-{index}.jpg", content),
                )
                self.assertEqual(result["status"], "created")
                self.ids[label] = result["id"]
                self.originals[label] = content
        self.assertEqual(len(set(self.ids.values())), sum(COUNTS.values()) + 1)

    def add(self, user, path, label, error=None):
        identity = self.ids[label]
        result = user.api(path + "/assets", dict(ids=[identity]), "PUT")
        expected = dict(id=identity, success=error is None)
        if error:
            expected["error"] = error
        self.assertEqual(result, [expected], label)

    def share(self):
        a, b, c = self.users.values()
        # Before partner access, even the administrator cannot add B's private asset.
        self.album_ids = {}
        for title, desc, owner, roles, members in ALBUMS:
            user = self.users[owner]
            album = user.api(
                "albums",
                dict(
                    albumName=title,
                    description=desc,
                    assetIds=[self.ids[m] for m in members if m[0] == owner],
                ),
            )
            self.album_ids[desc] = album["id"]
            path = "albums/" + album["id"]
            if roles:
                user.api(
                    path + "/users",
                    dict(
                        albumUsers=[
                            dict(userId=self.users[k].owner, role=v) for k, v in roles.items()
                        ]
                    ),
                    "PUT",
                )
            if desc == "family":
                self.add(a, path, "B2", "no_permission")
                for giver, recipient in [(a, b), (b, a)]:
                    giver.api("partners/" + recipient.owner, {}, "POST")
                self.add(a, path, "B2")
                self.add(b, path, "B2", "duplicate")
            elif desc == "holiday":
                self.add(a, path, "A3")
                self.add(b, path, "C3", "no_permission")
                with self.assertRaisesRegex(RuntimeError, "HTTP 400$"):
                    self.add(c, path, "C3")
                role_path = path + "/user/" + c.owner
                b.api(role_path, dict(role="editor"), "PUT")
                self.add(c, path, "C3")
                b.api(role_path, dict(role="viewer"), "PUT")
            elif desc == "memories-a":
                # A already sees C3 through Holiday. C is not A's partner.
                self.add(a, path, "C3")
            elif desc == "memories-b":
                role_path = path + "/user/" + c.owner
                b.api(role_path, dict(role="editor"), "PUT")
                self.add(c, path, "C4")
                b.api(role_path, dict(role="viewer"), "PUT")

            if members:
                user.api(path, dict(albumThumbnailAssetId=self.ids[members[-1]]), "PATCH")

    def check_export(self, name, archive, data):
        owned = {label for label in self.ids if label[0] == name}
        expected = {self.ids[k] for k in owned if k != "A10"}
        self.assertEqual(data["account_id"], self.users[name].owner)
        sidecars = list(archive.rglob("*.json"))
        self.assertCountEqual(
            [p for p in archive.rglob("*") if p.is_file() and p.suffix != ".json"],
            [p.with_suffix("") for p in sidecars],
        )
        self.assertCountEqual([json.loads(p.read_text())["id"] for p in sidecars], expected)
        by_id = {identity: k for k, identity in self.ids.items()}
        for p in sidecars:
            record = json.loads(p.read_text())
            self.assertEqual(record["ownerId"], self.users[name].owner)
            self.assertEqual(p.with_suffix("").read_bytes(), self.originals[by_id[record["id"]]])
        visible = set(owned)
        albums = {a["id"]: a for a in data["albums"]}
        expected_albums = set()
        for title, desc, owner, roles, members in ALBUMS:
            participants = {owner: "owner", **roles}
            if name not in participants:
                continue
            identity = self.album_ids[desc]
            expected_albums.add(identity)
            album = albums[identity]
            self.assertEqual((album["name"], album["description"]), (title, desc))
            if desc == "empty":
                self.assertIn(album["cover_asset_id"], (None, self.ids["A10"]))
            else:
                self.assertEqual(album["cover_asset_id"], self.ids[members[-1]])
            if desc in TRASH_ALBUMS:
                members = [*members, "A10"]
            self.assertCountEqual(album["asset_ids"], [self.ids[m] for m in members])
            self.assertCountEqual(
                album["users"],
                [dict(user_id=self.users[k].owner, role=v) for k, v in participants.items()],
            )
            visible.update(members)
        self.assertCountEqual([a["id"] for a in data["albums"]], expected_albums)
        self.assertCountEqual([a["id"] for a in data["assets"]], [self.ids[m] for m in visible])
        for row in data["assets"]:
            label = by_id[row["id"]]
            self.assertEqual(row["owner_id"], self.users[label[0]].owner)
            self.assertIs(row["is_trashed"], label == "A10")
            if label in owned:
                self.assertEqual(row["checksum"], hashlib.sha1(self.originals[label]).hexdigest())
        print(
            f"{name}: {len(expected)} originals, {len(visible) - len(owned)} foreign references, {len(albums)} albums",
            flush=True,
        )


if __name__ == "__main__":
    unittest.main()
