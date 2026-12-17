"""Validate and reconcile album covers and owned asset stacks."""

from typing import Any

from immich_ctl.album import AlbumClient, asset_id, owned_album
from immich_ctl.folder_validate import ValidationError
from immich_ctl.snapshot import list_stacks


def album_cover(row: dict[str, Any], members: set[str]) -> str | None:
    if row.get("cover_asset_id") is None:
        return None
    cover = asset_id(row["cover_asset_id"])
    if cover not in members:
        raise ValueError(f"Album cover {cover} is not an album member.")
    return cover


def active_album(
    members: list[str], cover: str | None, trashed: set[str]
) -> tuple[list[str], str | None, str | None]:
    active = [member for member in members if member not in trashed]
    count = len(members) - len(active)
    if not count:
        return active, cover, None
    notice = f"Excluded {count} trashed album {'member' if count == 1 else 'members'}."
    if cover in trashed:
        notice += " The saved cover is in trash."
        cover = None
    return active, cover, notice


def ensure_cover(
    client: AlbumClient, owner: str, target: str, cover: str, *, verified: bool
) -> None:
    def matches() -> bool:
        data = owned_album(client.read(f"/albums/{target}"), owner)
        if data["id"] != target:
            raise ValidationError(f"Unexpected cover album ID for {target}.")
        return data.get("albumThumbnailAssetId") == cover

    if matches():
        return
    if verified:
        raise ValidationError(f"Previously verified cover changed for album {target}.")
    client.request("PATCH", f"/albums/{target}", {"albumThumbnailAssetId": cover})
    if not matches():
        raise ValidationError(f"Could not verify cover for album {target}.")


def plan_stacks(
    rows: dict[str, dict[str, Any]],
    owned: set[str],
    wanted: set[str],
    subset: bool,
    deferred: list[str],
) -> dict[str, list[str]]:
    assigned: set[str] = set()
    result = {}
    for identity, row in rows.items():
        primary = asset_id(row["primary_asset_id"])
        ids = [asset_id(member) for member in row["asset_ids"]]
        members = set(ids)
        if (
            len(ids) < 2
            or len(ids) != len(members)
            or primary not in members
            or assigned.intersection(members)
        ):
            raise ValueError(f"Invalid or overlapping stack {identity}.")
        assigned.update(members)
        if not members <= owned:
            raise ValueError(f"Stack {identity} contains an unknown or foreign asset.")
        if members <= wanted:
            result[identity] = [primary, *sorted(members - {primary})]
        elif not subset or members.intersection(wanted):
            deferred.append(f"Stack {identity} includes trashed or unselected assets.")
    return result


def restore_stacks(
    client: AlbumClient,
    stacks: dict[str, list[str]],
    mapping: dict[str, str],
    saved: dict[str, str | None],
) -> dict[str, str]:
    """Never merge overlapping destination stacks. A lost POST can be matched by membership."""
    if not saved.keys() <= stacks.keys():
        raise ValidationError("Unexpected saved stack mapping.")
    if not stacks:
        return {}
    wanted = {old: [mapping[i] for i in ids] for old, ids in stacks.items()}

    def inspect(expected: dict[str, str | None]) -> dict[str, str]:
        by_member = {member: row for row in list_stacks(client) for member in row["asset_ids"]}
        found = {}
        for old, ids in wanted.items():
            row = next((by_member[i] for i in ids if i in by_member), None)
            if row is None:
                if old in expected:
                    raise ValidationError(f"Missing destination stack for {old}.")
                continue
            target = asset_id(row["id"])
            if (
                row["primary_asset_id"] != ids[0]
                or set(row["asset_ids"]) != set(ids)
                or (old in expected and expected[old] != target)
            ):
                raise ValidationError(f"Conflicting destination stack for {old}.")
            found[old] = target
        return found

    found = inspect(saved)
    if len(found) != len(wanted):
        for old, ids in wanted.items():
            if old not in found:
                # Immich takes the first asset as the primary.
                created = client.request("POST", "/stacks", {"assetIds": ids})
                found[old] = asset_id(created["id"])
        inspect(dict(found))
    return found
