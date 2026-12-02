from __future__ import annotations

import json
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .emby import EmbyClient
from .mcu_movies import INFINITY_SAGA_MOVIES
from .path_safety import looks_like_strm_side_path


MCU_INFINITY_SAGA_PLAYLIST = "漫威电影宇宙：无限传奇（上映顺序）"


def merge_emby_movie_versions(
    base_url: str,
    api_key: str,
    *,
    tmdb_id: int,
    user_id: str,
    existing_item_id: str,
    strm_item_id: str,
    approve_merge: bool = False,
    timeout: int = 20,
    client: Optional[EmbyClient] = None,
) -> Dict[str, object]:
    emby = client or EmbyClient(base_url, api_key, timeout=timeout)
    blockers: List[str] = []
    if int(tmdb_id or 0) <= 0:
        blockers.append("tmdb_id_required")
    if not user_id:
        blockers.append("emby_user_id_required")
    if not existing_item_id or not strm_item_id:
        blockers.append("existing_and_strm_item_ids_required")
    if existing_item_id and existing_item_id == strm_item_id:
        blockers.append("movie_version_item_ids_must_differ")

    before = _movies_for_tmdb(emby.movie_items(), tmdb_id) if not blockers else []
    before_user_view = _movies_for_tmdb(emby.movie_items(user_id), tmdb_id) if not blockers else []
    before_verification = _merge_verification(emby, before, before_user_view, user_id)
    already_grouped = bool(before_verification.get("ok"))
    report: Dict[str, object] = {
        "mode": "emby-mcu-movie-merge-versions",
        "ok": False,
        "dry_run": not approve_merge,
        "status": "blocked",
        "tmdb_id": int(tmdb_id or 0),
        "user_id": user_id,
        "requested_item_order": [existing_item_id, strm_item_id],
        "before": _movie_rows(before),
        "before_user_view": _movie_rows(before_user_view),
        "merge": {"skipped": True},
        "verification": {},
        "warnings": [],
        "blockers": blockers,
        "safety": "dry-run by default; approved mode calls only Emby Videos/MergeVersions with the existing item first and the STRM item second. No media file, STRM file, cloud object, playlist, collection, or filesystem entry is deleted",
    }
    if blockers:
        return report
    if already_grouped:
        report["ok"] = True
        report["status"] = "already_merged"
        report["dry_run"] = False
        report["verification"] = before_verification
        return report

    by_id = {str(item.get("Id") or ""): item for item in before}
    existing = by_id.get(str(existing_item_id))
    strm_item = by_id.get(str(strm_item_id))
    if existing is None:
        blockers.append("existing_movie_item_not_found_for_tmdb")
    if strm_item is None:
        blockers.append("strm_movie_item_not_found_for_tmdb")
    if strm_item is not None and not _item_has_strm_source(strm_item):
        blockers.append("new_movie_version_must_be_strm_side")
    if len(before) != 2:
        blockers.append("expected_exactly_two_unmerged_movie_items")
    if blockers:
        report["blockers"] = sorted(set(blockers))
        return report
    if not approve_merge:
        report["ok"] = True
        report["status"] = "ready_for_merge_approval"
        return report

    merge = emby.merge_versions([existing_item_id, strm_item_id])
    report["merge"] = merge
    if not merge.get("ok"):
        blockers.append("emby_merge_versions_request_failed")
        report["blockers"] = blockers
        report["status"] = "merge_request_failed"
        return report
    after = _movies_for_tmdb(emby.movie_items(), tmdb_id)
    after_user_view = _movies_for_tmdb(emby.movie_items(user_id), tmdb_id)
    verification = _merge_verification(emby, after, after_user_view, user_id)
    report["verification"] = verification
    if not verification.get("ok"):
        blockers.extend(str(item) for item in verification.get("blockers", []))
    report["ok"] = not blockers
    report["status"] = "merged_verified" if not blockers else "merge_verification_failed"
    report["blockers"] = sorted(set(blockers))
    return report


def sync_mcu_infinity_saga_playlist(
    base_url: str,
    api_key: str,
    *,
    user_id: str,
    verified_tmdb_ids: Iterable[int],
    playlist_name: str = MCU_INFINITY_SAGA_PLAYLIST,
    approve_sync: bool = False,
    timeout: int = 20,
    client: Optional[EmbyClient] = None,
) -> Dict[str, object]:
    emby = client or EmbyClient(base_url, api_key, timeout=timeout)
    blockers: List[str] = []
    verified = {int(item) for item in verified_tmdb_ids if int(item) > 0}
    manifest_ids = {movie.tmdb_id for movie in INFINITY_SAGA_MOVIES}
    if not user_id:
        blockers.append("emby_user_id_required")
    if not verified:
        blockers.append("verified_tmdb_ids_required")
    if verified - manifest_ids:
        blockers.append("verified_tmdb_id_outside_infinity_saga")

    movie_items = emby.movie_items(user_id) if not blockers else []
    desired_rows: List[Dict[str, object]] = []
    for movie in INFINITY_SAGA_MOVIES:
        if movie.tmdb_id not in verified:
            continue
        matches = _movies_for_tmdb(movie_items, movie.tmdb_id)
        if len(matches) != 1:
            blockers.append(f"tmdb_{movie.tmdb_id}_requires_one_canonical_movie_item")
            continue
        desired_rows.append(
            {
                "order": movie.order,
                "tmdb_id": movie.tmdb_id,
                "title": movie.title,
                "item_id": str(matches[0].get("Id") or ""),
            }
        )
    desired_ids = [str(item.get("item_id") or "") for item in desired_rows if item.get("item_id")]

    playlists = emby.playlists(user_id) if not blockers else []
    matches = [item for item in playlists if str(item.get("Name") or "") == playlist_name]
    if len(matches) > 1:
        blockers.append("duplicate_managed_playlist_name")
    playlist = matches[0] if len(matches) == 1 else {}
    playlist_id = str(playlist.get("Id") or "")
    current = emby.playlist_items(playlist_id, user_id) if playlist_id else []
    operations = _playlist_operations(current, desired_ids, create=not bool(playlist_id))
    report: Dict[str, object] = {
        "mode": "emby-mcu-infinity-saga-playlist-sync",
        "ok": not blockers,
        "dry_run": not approve_sync,
        "status": "ready_for_sync_approval" if not blockers and not approve_sync else "blocked" if blockers else "syncing",
        "playlist_name": playlist_name,
        "playlist_id": playlist_id,
        "verified_tmdb_ids": [movie.tmdb_id for movie in INFINITY_SAGA_MOVIES if movie.tmdb_id in verified],
        "desired_items": desired_rows,
        "desired_item_ids": desired_ids,
        "operations": operations,
        "results": [],
        "verification": {},
        "warnings": [],
        "blockers": sorted(set(blockers)),
        "safety": "dry-run by default; approved mode manages only the exact dedicated Infinity Saga playlist. It does not create a collection, delete media, merge versions, refresh Emby, or change any unrelated playlist",
    }
    if blockers or not approve_sync:
        return report

    results: List[Dict[str, object]] = []
    if not playlist_id:
        created = emby.create_playlist(playlist_name, desired_ids, user_id)
        results.append({"action": "create", "result": created})
        if not created.get("ok"):
            blockers.append("playlist_create_failed")
        response = created.get("response") if isinstance(created.get("response"), dict) else {}
        playlist_id = str(response.get("Id") or response.get("id") or "")
        if not playlist_id and not blockers:
            refreshed = [item for item in emby.playlists(user_id) if str(item.get("Name") or "") == playlist_name]
            if len(refreshed) == 1:
                playlist_id = str(refreshed[0].get("Id") or "")
        if not playlist_id:
            blockers.append("created_playlist_id_not_found")
    else:
        remove_entry_ids = [str(item) for item in operations.get("remove_entry_ids", []) if str(item)]
        if remove_entry_ids:
            removed = emby.remove_playlist_items(playlist_id, remove_entry_ids, user_id)
            results.append({"action": "remove", "entry_count": len(remove_entry_ids), "result": removed})
            if not removed.get("ok"):
                blockers.append("playlist_remove_items_failed")
        if not blockers:
            current = emby.playlist_items(playlist_id, user_id)
            current_ids = [str(item.get("Id") or "") for item in current]
            missing_ids = [item_id for item_id in desired_ids if item_id not in current_ids]
            if missing_ids:
                added = emby.add_playlist_items(playlist_id, missing_ids, user_id)
                results.append({"action": "add", "item_count": len(missing_ids), "result": added})
                if not added.get("ok"):
                    blockers.append("playlist_add_items_failed")
        if not blockers:
            for target_index, item_id in enumerate(desired_ids):
                current = emby.playlist_items(playlist_id, user_id)
                current_ids = [str(item.get("Id") or "") for item in current]
                if target_index < len(current_ids) and current_ids[target_index] == item_id:
                    continue
                row = next((item for item in current if str(item.get("Id") or "") == item_id), None)
                entry_id = str(row.get("PlaylistItemId") or "") if isinstance(row, dict) else ""
                if not entry_id:
                    blockers.append("playlist_entry_id_required_for_reorder")
                    break
                moved = emby.move_playlist_item(playlist_id, entry_id, target_index)
                results.append({"action": "move", "item_id": item_id, "new_index": target_index, "result": moved})
                if not moved.get("ok"):
                    blockers.append("playlist_move_item_failed")
                    break

    final_items = emby.playlist_items(playlist_id, user_id) if playlist_id and not blockers else []
    final_ids = [str(item.get("Id") or "") for item in final_items]
    verification = {
        "ok": final_ids == desired_ids,
        "item_count": len(final_ids),
        "item_ids": final_ids,
        "expected_item_count": len(desired_ids),
        "blockers": [] if final_ids == desired_ids else ["playlist_items_or_order_mismatch"],
    }
    if not verification["ok"]:
        blockers.extend(verification["blockers"])
    report["playlist_id"] = playlist_id
    report["results"] = results
    report["verification"] = verification
    report["ok"] = not blockers
    report["dry_run"] = False
    report["status"] = "synced_verified" if not blockers else "sync_verification_failed"
    report["blockers"] = sorted(set(blockers))
    return report


def render_emby_movie_versions_report(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    return "\n".join(
        [
            "# Emby MCU Movie Version Merge",
            "",
            f"- TMDB: `{report.get('tmdb_id', 0)}`",
            f"- Status: `{report.get('status', '')}`",
            f"- OK: `{bool(report.get('ok'))}`",
            f"- Dry run: `{bool(report.get('dry_run'))}`",
        ]
    )


def render_emby_mcu_playlist_report(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    return "\n".join(
        [
            "# Emby MCU Infinity Saga Playlist",
            "",
            f"- Name: `{report.get('playlist_name', '')}`",
            f"- Status: `{report.get('status', '')}`",
            f"- Items: `{len(report.get('desired_item_ids', []))}`",
            f"- OK: `{bool(report.get('ok'))}`",
            f"- Dry run: `{bool(report.get('dry_run'))}`",
        ]
    )


def _movies_for_tmdb(items: Sequence[Dict[str, object]], tmdb_id: int) -> List[Dict[str, object]]:
    expected = str(int(tmdb_id or 0))
    return [
        item
        for item in items
        if isinstance(item, dict)
        and str(item.get("Type") or "Movie").lower() == "movie"
        and _provider_tmdb_id(item) == expected
    ]


def _provider_tmdb_id(item: Dict[str, object]) -> str:
    provider_ids = item.get("ProviderIds") if isinstance(item.get("ProviderIds"), dict) else {}
    for key in ("Tmdb", "TMDB", "tmdb"):
        if provider_ids.get(key) not in (None, ""):
            return str(provider_ids.get(key))
    return ""


def _media_source_count(item: Dict[str, object]) -> int:
    sources = item.get("MediaSources") if isinstance(item.get("MediaSources"), list) else []
    return len([source for source in sources if isinstance(source, dict)])


def _item_has_strm_source(item: Dict[str, object]) -> bool:
    paths = [str(item.get("Path") or "")]
    paths.extend(
        str(source.get("Path") or "")
        for source in item.get("MediaSources", [])
        if isinstance(source, dict)
    )
    return any(looks_like_strm_side_path(path) or path.lower().endswith(".strm") for path in paths if path)


def _movie_rows(items: Sequence[Dict[str, object]]) -> List[Dict[str, object]]:
    return [
        {
            "item_id": str(item.get("Id") or ""),
            "name": str(item.get("Name") or ""),
            "tmdb_id": _provider_tmdb_id(item),
            "media_source_count": _media_source_count(item),
            "has_strm_source": _item_has_strm_source(item),
        }
        for item in items
    ]


def _merge_verification(
    emby: EmbyClient,
    underlying_items: Sequence[Dict[str, object]],
    canonical_items: Sequence[Dict[str, object]],
    user_id: str,
) -> Dict[str, object]:
    canonical_count = len(canonical_items)
    playback = (
        emby.playback_info(str(canonical_items[0].get("Id") or ""), user_id)
        if canonical_count == 1
        else {"ok": False, "http_status": 0, "media_sources": []}
    )
    playback_sources = playback.get("media_sources") if isinstance(playback.get("media_sources"), list) else []
    source_count = len([item for item in playback_sources if isinstance(item, dict)])
    has_strm = any(_item_has_strm_source(item) for item in underlying_items)
    has_original = any(not _item_has_strm_source(item) for item in underlying_items)
    blockers = []
    if len(underlying_items) != 2:
        blockers.append("merged_movie_underlying_item_count_mismatch")
    if canonical_count != 1:
        blockers.append("merged_movie_canonical_poster_count_mismatch")
    if canonical_count == 1 and not playback.get("ok"):
        blockers.append("merged_movie_playback_info_failed")
    if source_count < 2:
        blockers.append("merged_movie_media_sources_missing")
    if not has_strm:
        blockers.append("merged_movie_strm_source_missing")
    if not has_original:
        blockers.append("merged_movie_original_source_missing")
    return {
        "ok": not blockers,
        "underlying_item_count": len(underlying_items),
        "canonical_poster_count": canonical_count,
        "playback_info_http_status": int(playback.get("http_status") or 0),
        "playback_media_source_count": source_count,
        "has_strm_source": has_strm,
        "has_original_source": has_original,
        "blockers": blockers,
    }


def _playlist_operations(current: Sequence[Dict[str, object]], desired_ids: Sequence[str], *, create: bool) -> Dict[str, object]:
    if create:
        return {"create": True, "create_item_ids": list(desired_ids), "remove_entry_ids": [], "add_item_ids": [], "reorder": []}
    desired_set = set(desired_ids)
    seen = set()
    remove_entry_ids: List[str] = []
    retained_ids: List[str] = []
    for item in current:
        item_id = str(item.get("Id") or "")
        entry_id = str(item.get("PlaylistItemId") or "")
        if item_id not in desired_set or item_id in seen:
            if entry_id:
                remove_entry_ids.append(entry_id)
            continue
        seen.add(item_id)
        retained_ids.append(item_id)
    add_ids = [item_id for item_id in desired_ids if item_id not in seen]
    projected = retained_ids + add_ids
    reorder = [
        {"item_id": item_id, "new_index": index}
        for index, item_id in enumerate(desired_ids)
        if index >= len(projected) or projected[index] != item_id
    ]
    return {
        "create": False,
        "remove_entry_ids": remove_entry_ids,
        "add_item_ids": add_ids,
        "reorder": reorder,
    }
