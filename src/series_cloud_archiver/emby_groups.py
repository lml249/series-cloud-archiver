from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .config import load_env_file
from .emby import EmbyClient


GROUP_TYPES = {"collection", "playlist"}
EXPECTED_KEYS = {
    "collections": "collection_count",
    "collection_memberships": "collection_membership_count",
    "playlists": "playlist_count",
    "playlist_memberships": "playlist_membership_count",
}
STRM_MOVIE_MARKERS = (
    "/mv3/strm/movie/",
    "/strm/movie/",
)
CONCERT_MARKERS = (
    "/concert/",
    "/concerts/",
    "/concert movie/",
    "/concert movies/",
    "演唱会",
)


class EmbyGroupsClient(EmbyClient):
    """Narrow Emby API adapter for collections, playlists, and item access."""

    def __init__(self, base_url: str, api_key: str, timeout: int = 20) -> None:
        super().__init__(base_url, api_key, timeout=timeout)
        self._request_user_id = ""

    def _auth_headers(self) -> Dict[str, str]:
        headers = super()._auth_headers()
        if self._request_user_id:
            user_id = self._request_user_id.replace('"', "")
            headers["X-Emby-Authorization"] = (
                'MediaBrowser Client="series-cloud-archiver", Device="Server", '
                'DeviceId="series-cloud-archiver-emby-groups", Version="1", '
                f'UserId="{user_id}"'
            )
        return headers

    def collections(self) -> List[Dict[str, object]]:
        payload = self._get(
            "/emby/Items",
            {
                "Recursive": "true",
                "IncludeItemTypes": "BoxSet",
                "Fields": "ProviderIds,Path",
            },
        )
        return _payload_items(payload)

    def collection_items(self, collection_id: object) -> List[Dict[str, object]]:
        payload = self._get(
            "/emby/Items",
            {
                "ParentId": str(collection_id),
                "Fields": "Path,ProviderIds,MediaSources,ProductionYear",
            },
        )
        return _payload_items(payload)

    def enabled_users(self) -> List[Dict[str, object]]:
        payload = self._get("/emby/Users", {})
        users = payload if isinstance(payload, list) else []
        return [
            user
            for user in users
            if isinstance(user, dict)
            and str(user.get("Id") or "")
            and not bool((user.get("Policy") or {}).get("IsDisabled"))
        ]

    def create_collection(self, name: str, item_ids: Sequence[object]) -> Dict[str, object]:
        return self._post_empty(
            "/emby/Collections",
            {
                "Name": name,
                "Ids": _csv(item_ids),
                "IsLocked": "false",
            },
        )

    def add_collection_items(self, collection_id: object, item_ids: Sequence[object]) -> Dict[str, object]:
        return self._post_empty(
            f"/emby/Collections/{_quote(collection_id)}/Items",
            {"Ids": _csv(item_ids)},
        )

    def remove_collection_items(self, collection_id: object, item_ids: Sequence[object]) -> Dict[str, object]:
        return self._delete_empty(
            f"/emby/Collections/{_quote(collection_id)}/Items",
            {"Ids": _csv(item_ids)},
        )

    def share_read_access(
        self,
        item_ids: Sequence[object],
        user_ids: Sequence[object],
        actor_user_id: object,
        actor_access_token: str,
    ) -> Dict[str, object]:
        original_api_key = self.api_key
        self.api_key = actor_access_token
        self._request_user_id = str(actor_user_id)
        try:
            return self._post_json(
                "/emby/Items/Access",
                {
                    "ItemIds": [str(item_id) for item_id in item_ids if str(item_id)],
                    "UserIds": [str(user_id) for user_id in user_ids if str(user_id)],
                    "ItemAccess": "Read",
                },
            )
        finally:
            self._request_user_id = ""
            self.api_key = original_api_key

    def authenticated_user(self, actor_user_id: object, actor_access_token: str) -> Dict[str, object]:
        original_api_key = self.api_key
        self.api_key = actor_access_token
        self._request_user_id = str(actor_user_id)
        try:
            payload = self._get(f"/emby/Users/{_quote(actor_user_id)}", {})
            return payload if isinstance(payload, dict) else {}
        finally:
            self._request_user_id = ""
            self.api_key = original_api_key

    def visible_item_ids(self, user_id: object, item_ids: Sequence[object]) -> List[str]:
        payload = self._get(
            "/emby/Items",
            {
                "Ids": _csv(item_ids),
                "UserId": str(user_id),
                "Recursive": "true",
            },
        )
        return [str(item.get("Id") or "") for item in _payload_items(payload) if item.get("Id")]


def validate_manifest(manifest: object) -> List[str]:
    blockers: List[str] = []
    if not isinstance(manifest, dict):
        return ["manifest_must_be_an_object"]
    if manifest.get("version") != 1:
        blockers.append("manifest_version_must_be_1")
    groups = manifest.get("groups")
    if not isinstance(groups, list) or not groups:
        blockers.append("manifest_groups_required")
        return sorted(set(blockers))

    seen_groups = set()
    preferred_by_tmdb: Dict[int, set] = {}
    counts = {
        "collection_count": 0,
        "collection_membership_count": 0,
        "playlist_count": 0,
        "playlist_membership_count": 0,
    }
    for index, group in enumerate(groups):
        if not isinstance(group, dict):
            blockers.append(f"group_{index}_must_be_an_object")
            continue
        group_type = str(group.get("type") or "").strip()
        name = str(group.get("name") or "").strip()
        label = name or str(index)
        if group_type not in GROUP_TYPES:
            blockers.append(f"group_{label}_invalid_type")
        if not name:
            blockers.append(f"group_{index}_name_required")
        group_key = (group_type, name)
        if name and group_key in seen_groups:
            blockers.append(f"duplicate_manifest_{group_type}_name_{name}")
        seen_groups.add(group_key)

        items = group.get("items")
        if not isinstance(items, list) or not items:
            blockers.append(f"group_{label}_items_required")
            continue
        seen_tmdb = set()
        for item_index, item in enumerate(items):
            if not isinstance(item, dict):
                blockers.append(f"group_{label}_item_{item_index}_must_be_an_object")
                continue
            tmdb_id = _positive_int(item.get("tmdb_id"))
            if not tmdb_id:
                blockers.append(f"group_{label}_item_{item_index}_tmdb_id_required")
                continue
            if tmdb_id in seen_tmdb:
                blockers.append(f"group_{label}_duplicate_tmdb_id_{tmdb_id}")
            seen_tmdb.add(tmdb_id)
            if not str(item.get("title") or "").strip():
                blockers.append(f"group_{label}_tmdb_{tmdb_id}_title_required")
            if not _positive_int(item.get("year")):
                blockers.append(f"group_{label}_tmdb_{tmdb_id}_year_required")
            preferred = str(item.get("preferred_item_id") or "").strip()
            if preferred:
                preferred_by_tmdb.setdefault(tmdb_id, set()).add(preferred)

        if group_type == "collection":
            counts["collection_count"] += 1
            counts["collection_membership_count"] += len(items)
        elif group_type == "playlist":
            counts["playlist_count"] += 1
            counts["playlist_membership_count"] += len(items)

    for tmdb_id, item_ids in preferred_by_tmdb.items():
        if len(item_ids) > 1:
            blockers.append(f"tmdb_{tmdb_id}_conflicting_preferred_item_ids")

    expected = manifest.get("expected")
    if expected is not None and not isinstance(expected, dict):
        blockers.append("manifest_expected_must_be_an_object")
    elif isinstance(expected, dict):
        for manifest_key, count_key in EXPECTED_KEYS.items():
            expected_count = expected.get(manifest_key)
            if not isinstance(expected_count, int) or expected_count < 0:
                blockers.append(f"expected_{manifest_key}_must_be_a_nonnegative_integer")
            elif expected_count != counts[count_key]:
                blockers.append(f"expected_{manifest_key}_mismatch")
    fallback = manifest.get("allow_unowned_global_read_fallback", False)
    if not isinstance(fallback, bool):
        blockers.append("allow_unowned_global_read_fallback_must_be_boolean")
    return sorted(set(blockers))


def select_canonical_movie(
    movies: Sequence[Dict[str, object]],
    manifest_item: Dict[str, object],
) -> Tuple[Dict[str, object], str]:
    tmdb_id = _positive_int(manifest_item.get("tmdb_id"))
    if not tmdb_id:
        return {}, "manifest_item_tmdb_id_required"
    preferred_item_id = str(manifest_item.get("preferred_item_id") or "").strip()
    by_id = {str(item.get("Id") or ""): item for item in movies if str(item.get("Id") or "")}
    if preferred_item_id:
        preferred = by_id.get(preferred_item_id)
        if preferred is None:
            return {}, f"tmdb_{tmdb_id}_preferred_item_not_found"
        if _movie_tmdb_id(preferred) != tmdb_id:
            return {}, f"tmdb_{tmdb_id}_preferred_item_tmdb_mismatch"
        if _is_concert_item(preferred):
            return {}, f"tmdb_{tmdb_id}_preferred_item_is_concert"
        return dict(preferred), ""

    matching = [item for item in movies if _movie_tmdb_id(item) == tmdb_id]
    eligible = [item for item in matching if not _is_concert_item(item)]
    if not matching:
        return {}, f"tmdb_{tmdb_id}_movie_not_found"
    if not eligible:
        return {}, f"tmdb_{tmdb_id}_only_concert_versions_found"
    ranked = sorted((_movie_rank(item), str(item.get("Id") or ""), item) for item in eligible)
    best_rank = ranked[0][0]
    best = [row[2] for row in ranked if row[0] == best_rank]
    if len(best) != 1:
        return {}, f"tmdb_{tmdb_id}_canonical_version_ambiguous"
    return dict(best[0]), ""


def sync_emby_groups(
    base_url: str,
    api_key: str,
    manifest: object,
    *,
    approve_sync: bool = False,
    access_actor_user_id: str = "",
    access_token: str = "",
    timeout: int = 20,
    client: Optional[EmbyGroupsClient] = None,
) -> Dict[str, object]:
    emby = client or EmbyGroupsClient(base_url, api_key, timeout=timeout)
    validation_blockers = validate_manifest(manifest)
    report = _base_report(manifest, approve_sync, validation_blockers)
    if validation_blockers or not isinstance(manifest, dict):
        return report

    groups = [group for group in manifest.get("groups", []) if isinstance(group, dict)]
    has_playlists = any(str(group.get("type") or "") == "playlist" for group in groups)
    try:
        movies = emby.movie_items()
        collections = emby.collections()
        playlists = emby.playlists() if has_playlists else []
        enabled_users = emby.enabled_users() if has_playlists else []
    except Exception as exc:
        report["blockers"] = [f"preflight_api_failed:{type(exc).__name__}"]
        report["summary"]["blocker_count"] = 1
        report["status"] = "blocked"
        return report

    blockers: List[str] = []
    if has_playlists:
        if not enabled_users:
            blockers.append("enabled_emby_users_required_for_playlist_sharing")
        enabled_admins = [
            user for user in enabled_users if bool((user.get("Policy") or {}).get("IsAdministrator"))
        ]
        if not enabled_admins:
            blockers.append("enabled_emby_administrator_required_for_playlist_sharing")
        access_actor = next(
            (user for user in enabled_admins if str(user.get("Id") or "") == access_actor_user_id),
            None,
        )
        if not access_actor_user_id:
            blockers.append("emby_access_user_id_required")
        elif access_actor is None:
            blockers.append("emby_access_user_must_be_an_enabled_administrator")
        if not access_token:
            blockers.append("emby_access_token_required")
        if access_actor is not None and access_token:
            try:
                authenticated_user = emby.authenticated_user(access_actor_user_id, access_token)
                if str(authenticated_user.get("Id") or "") != access_actor_user_id:
                    blockers.append("emby_access_token_user_mismatch")
            except Exception as exc:
                blockers.append(f"emby_access_token_validation_failed:{type(exc).__name__}")
    collection_names = _groups_by_name(collections)
    playlist_names = _groups_by_name(playlists)
    preferred_by_tmdb = _preferred_item_ids(groups)
    canonical_by_tmdb: Dict[int, Dict[str, object]] = {}
    desired_groups: List[Dict[str, object]] = []

    for group in groups:
        group_type = str(group.get("type") or "")
        name = str(group.get("name") or "")
        existing_matches = (collection_names if group_type == "collection" else playlist_names).get(name, [])
        if len(existing_matches) > 1:
            blockers.append(f"duplicate_existing_{group_type}_name_{name}")
        existing = existing_matches[0] if len(existing_matches) == 1 else {}
        desired_items: List[Dict[str, object]] = []
        for manifest_item in group.get("items", []):
            tmdb_id = _positive_int(manifest_item.get("tmdb_id"))
            effective_item = dict(manifest_item)
            if tmdb_id in preferred_by_tmdb:
                effective_item["preferred_item_id"] = preferred_by_tmdb[tmdb_id]
            if tmdb_id not in canonical_by_tmdb:
                selected, blocker = select_canonical_movie(movies, effective_item)
                if blocker:
                    blockers.append(blocker)
                else:
                    canonical_by_tmdb[tmdb_id] = selected
            selected = canonical_by_tmdb.get(tmdb_id, {})
            desired_items.append(
                {
                    "tmdb_id": tmdb_id,
                    "title": str(manifest_item.get("title") or ""),
                    "year": _positive_int(manifest_item.get("year")),
                    "item_id": str(selected.get("Id") or ""),
                    "selected_name": str(selected.get("Name") or ""),
                    "selected_path": str(selected.get("Path") or ""),
                }
            )
        desired_ids = [str(item.get("item_id") or "") for item in desired_items if item.get("item_id")]
        current_items: List[Dict[str, object]] = []
        existing_id = str(existing.get("Id") or "")
        if existing_id and len(existing_matches) == 1:
            try:
                current_items = (
                    emby.collection_items(existing_id)
                    if group_type == "collection"
                    else emby.playlist_items(existing_id)
                )
            except Exception as exc:
                blockers.append(f"{group_type}_{name}_items_preflight_failed:{type(exc).__name__}")
        desired_groups.append(
            {
                "type": group_type,
                "name": name,
                "group_id": existing_id,
                "desired_items": desired_items,
                "desired_item_ids": desired_ids,
                "current_item_ids": [str(item.get("Id") or "") for item in current_items],
                "operations": _planned_operations(group_type, current_items, desired_ids, create=not bool(existing_id)),
                "results": [],
                "verification": {},
            }
        )

    blockers = sorted(set(blockers))
    report["groups"] = desired_groups
    report["enabled_users"] = [
        {"id": str(user.get("Id") or ""), "name": str(user.get("Name") or "")}
        for user in enabled_users
    ]
    report["summary"]["enabled_user_count"] = len(enabled_users)
    report["blockers"] = blockers
    report["summary"]["blocker_count"] = len(blockers)
    if blockers:
        report["status"] = "blocked"
        report["ok"] = False
        return report
    report["ok"] = True
    report["status"] = "ready_for_sync_approval"
    if not approve_sync:
        return report

    writes = 0
    try:
        for group in desired_groups:
            group_writes = _apply_group(emby, group)
            writes += group_writes
        playlist_ids = [
            str(group.get("group_id") or "")
            for group in desired_groups
            if group["type"] == "playlist" and str(group.get("group_id") or "")
        ]
        if playlist_ids:
            user_ids = [str(user.get("Id") or "") for user in enabled_users]
            access_result = emby.share_read_access(
                playlist_ids,
                user_ids,
                access_actor_user_id,
                access_token,
            )
            writes += 1
            report["access"] = {
                "item_access": "Read",
                "playlist_ids": playlist_ids,
                "user_ids": user_ids,
                "actor_user_id": access_actor_user_id,
                "result": access_result,
                "verification": {},
            }
            access_status = int(access_result.get("http_status") or 0)
            allow_global_read = manifest.get("allow_unowned_global_read_fallback") is True
            if not access_result.get("ok") and (access_status != 403 or not allow_global_read):
                raise _SyncFailure("playlist_read_access_share_failed")
            visibility = {}
            for user_id in user_ids:
                visible = set(emby.visible_item_ids(user_id, playlist_ids))
                missing = [item_id for item_id in playlist_ids if item_id not in visible]
                visibility[user_id] = {"visible_playlist_ids": sorted(visible), "missing_playlist_ids": missing}
                if missing:
                    raise _SyncFailure(f"user_{user_id}_playlist_read_access_verification_failed")
            if access_result.get("ok"):
                access_mode = "explicit_read_acl"
            elif access_status == 403:
                # Emby 4.9 makes unowned playlists globally readable but forbids user-managed ACLs.
                access_mode = "unowned_global_read"
                report["warnings"].append("emby_unowned_playlist_explicit_read_acl_not_supported")
            report["access"]["verification"] = {
                "ok": True,
                "access_mode": access_mode,
                "users": visibility,
            }
        else:
            report["access"] = {
                "skipped": True,
                "reason": "no_playlists_in_manifest",
                "playlist_ids": [],
            }
    except _SyncFailure as exc:
        blockers.append(str(exc))
    except Exception as exc:
        blockers.append(f"sync_api_failed:{type(exc).__name__}")

    report["blockers"] = sorted(set(blockers))
    report["summary"]["blocker_count"] = len(report["blockers"])
    report["summary"]["write_count"] = writes
    report["dry_run"] = False
    report["ok"] = not report["blockers"]
    report["status"] = "synced_verified" if report["ok"] else "partial_failure"
    return report


def _apply_group(emby: EmbyGroupsClient, group: Dict[str, object]) -> int:
    group_type = str(group.get("type") or "")
    name = str(group.get("name") or "")
    group_id = str(group.get("group_id") or "")
    desired_ids = [str(item_id) for item_id in group.get("desired_item_ids", [])]
    results = group["results"]
    writes = 0
    if not group_id:
        result = (
            emby.create_collection(name, desired_ids)
            if group_type == "collection"
            else emby.create_playlist(name, desired_ids, "")
        )
        writes += 1
        results.append({"action": "create", "result": result})
        if not result.get("ok"):
            raise _SyncFailure(f"{group_type}_{name}_create_failed")
        response = result.get("response") if isinstance(result.get("response"), dict) else {}
        group_id = str(response.get("Id") or response.get("id") or "")
        if not group_id:
            rows = emby.collections() if group_type == "collection" else emby.playlists()
            matches = [row for row in rows if str(row.get("Name") or "") == name]
            if len(matches) == 1:
                group_id = str(matches[0].get("Id") or "")
        if not group_id:
            raise _SyncFailure(f"{group_type}_{name}_created_id_not_found")
        group["group_id"] = group_id
    elif group_type == "collection":
        current = emby.collection_items(group_id)
        current_ids = [str(item.get("Id") or "") for item in current]
        extras = [item_id for item_id in current_ids if item_id not in desired_ids]
        if extras:
            result = emby.remove_collection_items(group_id, extras)
            writes += 1
            results.append({"action": "remove", "item_ids": extras, "result": result})
            if not result.get("ok"):
                raise _SyncFailure(f"collection_{name}_remove_failed")
        current = emby.collection_items(group_id)
        current_ids = [str(item.get("Id") or "") for item in current]
        missing = [item_id for item_id in desired_ids if item_id not in current_ids]
        if missing:
            result = emby.add_collection_items(group_id, missing)
            writes += 1
            results.append({"action": "add", "item_ids": missing, "result": result})
            if not result.get("ok"):
                raise _SyncFailure(f"collection_{name}_add_failed")
    else:
        writes += _sync_existing_playlist(emby, group_id, name, desired_ids, results)

    final = emby.collection_items(group_id) if group_type == "collection" else emby.playlist_items(group_id)
    final_ids = [str(item.get("Id") or "") for item in final]
    verified = (
        len(final_ids) == len(desired_ids) and set(final_ids) == set(desired_ids)
        if group_type == "collection"
        else final_ids == desired_ids
    )
    group["verification"] = {
        "ok": verified,
        "item_ids": final_ids,
        "expected_item_ids": desired_ids,
    }
    if not verified:
        raise _SyncFailure(f"{group_type}_{name}_membership_verification_failed")
    return writes


def _sync_existing_playlist(
    emby: EmbyGroupsClient,
    playlist_id: str,
    name: str,
    desired_ids: List[str],
    results: List[Dict[str, object]],
) -> int:
    writes = 0
    current = emby.playlist_items(playlist_id)
    seen = set()
    remove_entry_ids = []
    for item in current:
        item_id = str(item.get("Id") or "")
        if item_id not in desired_ids or item_id in seen:
            entry_id = str(item.get("PlaylistItemId") or "")
            if not entry_id:
                raise _SyncFailure(f"playlist_{name}_entry_id_required_for_remove")
            remove_entry_ids.append(entry_id)
        seen.add(item_id)
    if remove_entry_ids:
        result = emby.remove_playlist_items(playlist_id, remove_entry_ids, "")
        writes += 1
        results.append({"action": "remove", "entry_ids": remove_entry_ids, "result": result})
        if not result.get("ok"):
            raise _SyncFailure(f"playlist_{name}_remove_failed")
    current_ids = [str(item.get("Id") or "") for item in emby.playlist_items(playlist_id)]
    missing = [item_id for item_id in desired_ids if item_id not in current_ids]
    if missing:
        result = emby.add_playlist_items(playlist_id, missing, "")
        writes += 1
        results.append({"action": "add", "item_ids": missing, "result": result})
        if not result.get("ok"):
            raise _SyncFailure(f"playlist_{name}_add_failed")
    for target_index, item_id in enumerate(desired_ids):
        current = emby.playlist_items(playlist_id)
        current_ids = [str(item.get("Id") or "") for item in current]
        if target_index < len(current_ids) and current_ids[target_index] == item_id:
            continue
        row = next((item for item in current if str(item.get("Id") or "") == item_id), None)
        entry_id = str(row.get("PlaylistItemId") or "") if isinstance(row, dict) else ""
        if not entry_id:
            raise _SyncFailure(f"playlist_{name}_entry_id_required_for_reorder")
        result = emby.move_playlist_item(playlist_id, entry_id, target_index)
        writes += 1
        results.append({"action": "move", "item_id": item_id, "new_index": target_index, "result": result})
        if not result.get("ok"):
            raise _SyncFailure(f"playlist_{name}_move_failed")
    return writes


def _planned_operations(
    group_type: str,
    current: Sequence[Dict[str, object]],
    desired_ids: Sequence[str],
    *,
    create: bool,
) -> Dict[str, object]:
    current_ids = [str(item.get("Id") or "") for item in current]
    if create:
        return {"create": True, "remove_count": 0, "add_count": len(desired_ids), "reorder_required": False}
    return {
        "create": False,
        "remove_count": sum(1 for item_id in current_ids if item_id not in desired_ids),
        "add_count": sum(1 for item_id in desired_ids if item_id not in current_ids),
        "reorder_required": group_type == "playlist" and current_ids != list(desired_ids),
    }


def _base_report(manifest: object, approve_sync: bool, blockers: List[str]) -> Dict[str, object]:
    counts = _manifest_counts(manifest)
    return {
        "mode": "emby-groups-sync",
        "ok": False,
        "dry_run": not approve_sync,
        "status": "blocked",
        "summary": {
            **counts,
            "enabled_user_count": 0,
            "blocker_count": len(blockers),
            "write_count": 0,
        },
        "groups": [],
        "enabled_users": [],
        "access": {},
        "blockers": blockers,
        "warnings": [],
        "safety": "dry-run by default; approved mode changes only named Emby collection and playlist memberships, playlist order, and playlist Read access. It does not merge or delete media versions, edit metadata, refresh libraries, or modify files",
    }


def _manifest_counts(manifest: object) -> Dict[str, int]:
    counts = {
        "collection_count": 0,
        "collection_membership_count": 0,
        "playlist_count": 0,
        "playlist_membership_count": 0,
    }
    if not isinstance(manifest, dict) or not isinstance(manifest.get("groups"), list):
        return counts
    for group in manifest["groups"]:
        if not isinstance(group, dict) or not isinstance(group.get("items"), list):
            continue
        group_type = str(group.get("type") or "")
        if group_type == "collection":
            counts["collection_count"] += 1
            counts["collection_membership_count"] += len(group["items"])
        elif group_type == "playlist":
            counts["playlist_count"] += 1
            counts["playlist_membership_count"] += len(group["items"])
    return counts


def _preferred_item_ids(groups: Sequence[Dict[str, object]]) -> Dict[int, str]:
    result = {}
    for group in groups:
        for item in group.get("items", []):
            if not isinstance(item, dict):
                continue
            tmdb_id = _positive_int(item.get("tmdb_id"))
            preferred = str(item.get("preferred_item_id") or "").strip()
            if tmdb_id and preferred:
                result[tmdb_id] = preferred
    return result


def _movie_tmdb_id(item: Dict[str, object]) -> int:
    provider_ids = item.get("ProviderIds") if isinstance(item.get("ProviderIds"), dict) else {}
    for key, value in provider_ids.items():
        if str(key).lower() == "tmdb":
            return _positive_int(value)
    return 0


def _movie_paths(item: Dict[str, object]) -> List[str]:
    paths = [str(item.get("Path") or "")]
    for source in item.get("MediaSources") or []:
        if isinstance(source, dict):
            paths.append(str(source.get("Path") or ""))
    return [path.replace("\\", "/") for path in paths if path]


def _movie_rank(item: Dict[str, object]) -> int:
    primary_path = str(item.get("Path") or "").replace("\\", "/").lower()
    if primary_path:
        return 2 if _looks_like_strm_path(primary_path) else 0
    lowered = [path.lower() for path in _movie_paths(item)]
    strm_paths = [
        path
        for path in lowered
        if _looks_like_strm_path(path)
    ]
    if lowered and len(strm_paths) == len(lowered):
        return 2
    return 0 if lowered else 1


def _looks_like_strm_path(path: str) -> bool:
    return path.endswith(".strm") or any(marker in path for marker in STRM_MOVIE_MARKERS)


def _is_concert_item(item: Dict[str, object]) -> bool:
    return any(any(marker in path.lower() for marker in CONCERT_MARKERS) for path in _movie_paths(item))


def _groups_by_name(groups: Sequence[Dict[str, object]]) -> Dict[str, List[Dict[str, object]]]:
    result: Dict[str, List[Dict[str, object]]] = {}
    for group in groups:
        result.setdefault(str(group.get("Name") or ""), []).append(group)
    return result


def _payload_items(payload: object) -> List[Dict[str, object]]:
    if not isinstance(payload, dict):
        return []
    return [item for item in payload.get("Items", []) if isinstance(item, dict)]


def _positive_int(value: object) -> int:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _quote(value: object) -> str:
    return urllib.parse.quote(str(value), safe="")


def _csv(values: Iterable[object]) -> str:
    return ",".join(str(value) for value in values if str(value))


class _SyncFailure(RuntimeError):
    pass


def _load_manifest(path: str) -> object:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Dry-run-first exact sync for Emby collections and playlists")
    parser.add_argument("--env-file", required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--approve-sync", action="store_true")
    parser.add_argument("--output", default="")
    parser.add_argument("--timeout", type=int, default=20)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        values = load_env_file(args.env_file)
        base_url = values.get("EMBY_BASE_URL", "")
        api_key = values.get("EMBY_API_KEY", "")
        manifest = _load_manifest(args.manifest)
        if not base_url or not api_key:
            raise ValueError("EMBY_BASE_URL and EMBY_API_KEY are required")
        report = sync_emby_groups(
            base_url,
            api_key,
            manifest,
            approve_sync=args.approve_sync,
            access_actor_user_id=values.get("EMBY_ACCESS_USER_ID", ""),
            access_token=values.get("EMBY_ACCESS_TOKEN", ""),
            timeout=args.timeout,
        )
    except Exception as exc:
        report = {
            "mode": "emby-groups-sync",
            "ok": False,
            "dry_run": not args.approve_sync,
            "status": "input_error",
            "blockers": [f"{type(exc).__name__}:{exc}"],
        }
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered + "\n", encoding="utf-8")
    else:
        sys.stdout.write(rendered + "\n")
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
