import unittest
from unittest.mock import Mock
from uuid import uuid4

from immich_ctl.folder_validate import ValidationError
from immich_ctl.restore_relationships import (
    active_album,
    album_cover,
    ensure_cover,
    plan_stacks,
    restore_stacks,
)


def uid():
    return str(uuid4())


class RelationshipTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.a, self.b, self.c, self.d = [uid() for _ in range(4)]
        self.old, self.new = uid(), uid()
        self.plan = {self.old: [self.a, self.b]}
        self.mapping = {self.a: self.c, self.b: self.d}

    def test_trashed_cover_is_unset_and_active_order_is_preserved(self):
        self.assertEqual(
            active_album([self.c, self.a, self.b], self.a, {self.a}),
            (
                [self.c, self.b],
                None,
                "Excluded 1 trashed album member. The saved cover is in trash.",
            ),
        )

    def test_cover_validation(self):
        self.assertIsNone(album_cover({}, set()))
        self.assertIsNone(album_cover({"cover_asset_id": None}, set()))
        self.assertEqual(album_cover({"cover_asset_id": self.a.upper()}, {self.a}), self.a)
        with self.assertRaisesRegex(ValueError, self.a):
            album_cover({"cover_asset_id": self.a}, {self.b})

    def test_cover_apply_verify_resume(self):
        album = dict(id=self.a, albumName="A", ownerId=self.b)
        correct = dict(album, albumThumbnailAssetId=self.c)
        self.client.read.side_effect = [album, correct, correct, correct]
        for verified in (False, False, True):
            ensure_cover(self.client, self.b, self.a, self.c, verified=verified)
        self.client.request.assert_called_once_with(
            "PATCH", "/albums/" + self.a, {"albumThumbnailAssetId": self.c}
        )
        self.assertEqual(
            [c.args for c in self.client.read.call_args_list], [("/albums/" + self.a,)] * 4
        )

    def test_cover_rejects_changed_owner_id_and_ignored_write(self):
        album = dict(id=self.a, albumName="A", ownerId=self.b, albumThumbnailAssetId=self.d)
        for row, verified, writes in [
            (dict(album, ownerId=self.c), False, 0),
            (dict(album, id=self.c), False, 0),
            (album, True, 0),
            (album, False, 1),
        ]:
            client = Mock()
            client.read.return_value = row
            with self.assertRaisesRegex(ValidationError, "album|cover"):
                ensure_cover(client, self.b, self.a, self.c, verified=verified)
            self.assertEqual(client.request.call_count, writes)

    def test_stack_planning(self):
        a, b, c, d = self.a, self.b, self.c, self.d
        rows = {
            self.old: dict(asset_ids=[b, a], primary_asset_id=a),
            self.new: dict(asset_ids=[c, d], primary_asset_id=d),
        }
        owned = {a, b, c, d}
        for subset, wanted, count in [(False, {a, b}, 1), (True, {a, b}, 0), (True, {a, b, d}, 1)]:
            deferred = []
            self.assertEqual(plan_stacks(rows, owned, wanted, subset, deferred), self.plan)
            self.assertEqual(
                deferred, [f"Stack {self.new} includes trashed or unselected assets."] * count
            )
        self.assertEqual(
            plan_stacks(rows, owned, owned, False, []), {self.old: [a, b], self.new: [d, c]}
        )
        for ids in ([d], [d, d, c], [a, d], [a, c], [d, uid()]):
            rows[self.new]["asset_ids"] = ids
            with self.assertRaisesRegex(ValueError, self.new):
                plan_stacks(rows, owned, owned, False, [])

    def stack(self, *members, primary=None):
        return dict(
            id=self.new, primaryAssetId=primary or self.c, assets=[dict(id=m) for m in members]
        )

    def restore(self, saved=None):
        return restore_stacks(self.client, self.plan, self.mapping, saved or {})

    def test_create_verify_and_reuse(self):
        rows = [self.stack(self.d, self.c)]
        self.client.read.side_effect = [[], rows, rows, rows]
        self.client.request.return_value = {"id": self.new}
        result = {self.old: self.new}
        self.assertEqual(self.restore(), result)
        self.assertEqual(self.restore(), result)
        self.assertEqual(self.restore(result), result)
        self.client.request.assert_called_once_with(
            "POST", "/stacks", {"assetIds": [self.c, self.d]}
        )
        self.assertEqual([c.args for c in self.client.read.call_args_list], [("/stacks",)] * 4)

    def test_conflicting_destination_stops_before_creation(self):
        for rows, saved in [
            ([], {self.old: self.new}),
            ([], {self.new: self.old}),
            ([self.stack(self.c, self.d)], {self.old: uid()}),
            ([self.stack(self.c, self.d, primary=self.d)], {}),
            ([self.stack(self.d, uid(), primary=self.d)], {}),
            ([self.stack(self.c, self.d, uid())], {}),
        ]:
            self.client.read.return_value = rows
            with self.assertRaisesRegex(ValidationError, "stack"):
                self.restore(saved)
        self.client.request.assert_not_called()

    def test_ignored_or_wrong_creation_fails_readback(self):
        self.client.request.return_value = {"id": uid()}
        for rows in ([], [self.stack(self.c, self.d)]):
            self.client.read.side_effect = [[], rows]
            with self.assertRaisesRegex(ValidationError, self.old):
                self.restore()

    def test_mixed_existing_and_new_stacks(self):
        first = self.stack(self.c, self.d)
        second = dict(self.stack(self.b, self.a, primary=self.b), id=uid())
        self.client.read.side_effect = [[first], [second, first]]
        self.client.request.return_value = second
        self.plan = {self.new: [self.d, self.c], **self.plan}
        self.mapping.update({self.d: self.b, self.c: self.a})
        self.assertEqual(self.restore(), {self.old: self.new, self.new: second["id"]})
        self.client.request.assert_called_once_with(
            "POST", "/stacks", {"assetIds": [self.b, self.a]}
        )

    def test_unexpected_mapping(self):
        with self.assertRaisesRegex(ValidationError, "^Unexpected saved stack mapping[.]$"):
            self.restore({self.new: self.old})
        self.client.read.assert_not_called()

    def test_no_stacks_no_reads(self):
        self.assertEqual(restore_stacks(self.client, {}, {}, {}), {})
        self.client.read.assert_not_called()
