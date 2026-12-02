from __future__ import annotations

import os
import sqlite3
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .cleanup_verify import verify_strm_paths
from .episode import episode_signal
from .models import EmbyEvidence, FileSystemSeries
from .path_safety import cloud_media_paths, non_strm_side_paths
from .redaction import redact_sensitive_data, redact_sensitive_text


REFRESH_LIBRARY_TASK_KEY = "RefreshLibrary"


class EmbyClient:
    def __init__(self, base_url: str, api_key: str, timeout: int = 20) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _auth_headers(self) -> Dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["X-Emby-Token"] = self.api_key
        return headers

    def _get(self, path: str, query: Dict[str, str]) -> object:
        url = _url_with_query(f"{self.base_url}{path}", query)
        request = urllib.request.Request(url, headers=self._auth_headers())
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            text = response.read().decode("utf-8", "replace")
        return json.loads(text) if text else {}

    def _post_empty(self, path: str, query: Optional[Dict[str, str]] = None) -> Dict[str, object]:
        url = _url_with_query(f"{self.base_url}{path}", query or {})
        request = urllib.request.Request(url, data=b"", headers=self._auth_headers(), method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                text = response.read().decode("utf-8", "replace")
                return {
                    "http_status": response.status,
                    "ok": 200 <= response.status < 300,
                    "response": _parse_json_object(text),
                }
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            return {
                "http_status": exc.code,
                "ok": False,
                "response": _parse_json_object(text),
            }

    def _post_json(self, path: str, body: Dict[str, object], query: Optional[Dict[str, str]] = None) -> Dict[str, object]:
        url = _url_with_query(f"{self.base_url}{path}", query or {})
        headers = {**self._auth_headers(), "Content-Type": "application/json"}
        request = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                text = response.read().decode("utf-8", "replace")
                return {
                    "http_status": response.status,
                    "ok": 200 <= response.status < 300,
                    "response": _parse_json_object(text),
                }
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            return {
                "http_status": exc.code,
                "ok": False,
                "response": _parse_json_object(text),
            }

    def _delete_empty(self, path: str, query: Optional[Dict[str, str]] = None) -> Dict[str, object]:
        url = _url_with_query(f"{self.base_url}{path}", query or {})
        request = urllib.request.Request(url, data=b"", headers=self._auth_headers(), method="DELETE")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                text = response.read().decode("utf-8", "replace")
                return {
                    "http_status": response.status,
                    "ok": 200 <= response.status < 300,
                    "response": _parse_json_object(text),
                }
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            return {
                "http_status": exc.code,
                "ok": False,
                "response": _parse_json_object(text),
            }

    def series_items(self) -> List[Dict[str, object]]:
        payload = self._get(
            "/emby/Items",
            {
                "Recursive": "true",
                "IncludeItemTypes": "Series",
                "Fields": "Path,RecursiveItemCount,ProviderIds",
            },
        )
        if not isinstance(payload, dict):
            return []
        return list(payload.get("Items") or [])

    def movie_items(self, user_id: str = "") -> List[Dict[str, object]]:
        query = {
            "Recursive": "true",
            "IncludeItemTypes": "Movie",
            "Fields": "Path,ProviderIds,MediaSources,MediaStreams,ProductionYear,PresentationUniqueKey",
        }
        if user_id:
            query["UserId"] = user_id
        payload = self._get("/emby/Items", query)
        if not isinstance(payload, dict):
            return []
        return [item for item in payload.get("Items", []) if isinstance(item, dict)]

    def playback_info(self, item_id: object, user_id: str) -> Dict[str, object]:
        if not item_id or not user_id:
            return {"ok": False, "http_status": 0, "media_sources": [], "error": "item_id_and_user_id_required"}
        result = self._post_json(
            f"/emby/Items/{urllib.parse.quote(str(item_id), safe='')}/PlaybackInfo",
            {"DeviceProfile": {}},
            {"UserId": user_id},
        )
        payload = result.get("response") if isinstance(result.get("response"), dict) else {}
        sources = [item for item in payload.get("MediaSources", []) if isinstance(item, dict)]
        return {
            "ok": bool(result.get("ok")),
            "http_status": int(result.get("http_status") or 0),
            "media_sources": sources,
        }

    def playlists(self, user_id: str = "") -> List[Dict[str, object]]:
        query = {
            "Recursive": "true",
            "IncludeItemTypes": "Playlist",
            "Fields": "ProviderIds,Path",
        }
        if user_id:
            query["UserId"] = user_id
        payload = self._get("/emby/Items", query)
        if not isinstance(payload, dict):
            return []
        return [item for item in payload.get("Items", []) if isinstance(item, dict)]

    def playlist_items(self, playlist_id: object, user_id: str = "") -> List[Dict[str, object]]:
        query = {"Fields": "Path,ProviderIds,MediaSources"}
        if user_id:
            query["UserId"] = user_id
        payload = self._get(
            f"/emby/Playlists/{urllib.parse.quote(str(playlist_id), safe='')}/Items",
            query,
        )
        if not isinstance(payload, dict):
            return []
        return [item for item in payload.get("Items", []) if isinstance(item, dict)]

    def merge_versions(self, item_ids: Sequence[object]) -> Dict[str, object]:
        normalized = [str(item).strip() for item in item_ids if str(item).strip()]
        if len(normalized) < 2 or len(set(normalized)) != len(normalized):
            return {"ok": False, "http_status": 0, "response": {}, "error": "two_unique_item_ids_required"}
        return self._post_empty("/emby/Videos/MergeVersions", {"Ids": ",".join(normalized)})

    def create_playlist(self, name: str, item_ids: Sequence[object], user_id: str = "") -> Dict[str, object]:
        query = {
            "Name": str(name),
            "Ids": ",".join(str(item) for item in item_ids if str(item)),
            "MediaType": "Video",
        }
        if user_id:
            query["UserId"] = user_id
        return self._post_empty("/emby/Playlists", query)

    def add_playlist_items(self, playlist_id: object, item_ids: Sequence[object], user_id: str = "") -> Dict[str, object]:
        query = {"Ids": ",".join(str(item) for item in item_ids if str(item))}
        if user_id:
            query["UserId"] = user_id
        return self._post_empty(
            f"/emby/Playlists/{urllib.parse.quote(str(playlist_id), safe='')}/Items",
            query,
        )

    def remove_playlist_items(self, playlist_id: object, entry_ids: Sequence[object], user_id: str = "") -> Dict[str, object]:
        query = {"EntryIds": ",".join(str(item) for item in entry_ids if str(item))}
        if user_id:
            query["UserId"] = user_id
        return self._delete_empty(
            f"/emby/Playlists/{urllib.parse.quote(str(playlist_id), safe='')}/Items",
            query,
        )

    def move_playlist_item(self, playlist_id: object, entry_id: object, new_index: int) -> Dict[str, object]:
        return self._post_empty(
            "/emby/Playlists/{playlist}/Items/{entry}/Move/{index}".format(
                playlist=urllib.parse.quote(str(playlist_id), safe=""),
                entry=urllib.parse.quote(str(entry_id), safe=""),
                index=int(new_index),
            )
        )

    def item(self, item_id: object) -> Dict[str, object]:
        items_payload = self._get(
            "/emby/Items",
            {
                "Ids": str(item_id),
                "Fields": "Path,ProviderIds,RecursiveItemCount,MediaSources,MediaStreams,ProductionYear",
            },
        )
        if isinstance(items_payload, dict):
            items = list(items_payload.get("Items") or [])
            if items and isinstance(items[0], dict):
                return items[0]
        payload = self._get(
            f"/emby/Items/{urllib.parse.quote(str(item_id), safe='')}",
            {"Fields": "Path"},
        )
        return payload if isinstance(payload, dict) else {}

    def refresh_library(self) -> Dict[str, object]:
        return self._post_empty("/emby/Library/Refresh")

    def refresh_item(
        self,
        item_id: object,
        recursive: bool = True,
        metadata_refresh_mode: str = "Default",
        image_refresh_mode: str = "Default",
        replace_all_metadata: bool = False,
        replace_all_images: bool = False,
    ) -> Dict[str, object]:
        query = {
            "Recursive": str(recursive).lower(),
            "MetadataRefreshMode": metadata_refresh_mode,
            "ImageRefreshMode": image_refresh_mode,
            "ReplaceAllMetadata": str(replace_all_metadata).lower(),
            "ReplaceAllImages": str(replace_all_images).lower(),
        }
        return self._post_json(
            f"/emby/Items/{urllib.parse.quote(str(item_id), safe='')}/Refresh",
            {
                "Recursive": recursive,
                "MetadataRefreshMode": metadata_refresh_mode,
                "ImageRefreshMode": image_refresh_mode,
                "ReplaceAllMetadata": replace_all_metadata,
                "ReplaceAllImages": replace_all_images,
            },
            query=query,
        )

    def notify_media_updated(self, paths: Sequence[str], update_type: str = "Created") -> Dict[str, object]:
        updates = [{"Path": path, "UpdateType": update_type} for path in paths if path]
        return self._post_json("/emby/Library/Media/Updated", {"Updates": updates})

    def delete_item(self, item_id: object) -> Dict[str, object]:
        return self._delete_empty(f"/emby/Items/{urllib.parse.quote(str(item_id), safe='')}")

    def scheduled_tasks(self) -> List[Dict[str, object]]:
        payload = self._get("/emby/ScheduledTasks", {})
        return list(payload) if isinstance(payload, list) else []

    def cancel_running_task(self, task_id: object) -> Dict[str, object]:
        return self._delete_empty(f"/emby/ScheduledTasks/Running/{urllib.parse.quote(str(task_id), safe='')}")

    def task_by_key(self, key: str) -> Dict[str, object]:
        for task in self.scheduled_tasks():
            if task.get("Key") == key:
                return task
        return {}

    def wait_for_task(
        self,
        key: str,
        poll_seconds: float = 10.0,
        max_wait_seconds: int = 900,
    ) -> Dict[str, object]:
        started = time.monotonic()
        polls: List[Dict[str, object]] = []
        seen_running = False
        timed_out = False
        while True:
            task = self.task_by_key(key)
            state = str(task.get("State") or "")
            last = task.get("LastExecutionResult") if isinstance(task.get("LastExecutionResult"), dict) else {}
            polls.append(
                {
                    "state": state,
                    "last_status": last.get("Status"),
                    "last_start_utc": last.get("StartTimeUtc"),
                    "last_end_utc": last.get("EndTimeUtc"),
                }
            )
            if state == "Running":
                seen_running = True
            elapsed = time.monotonic() - started
            if state != "Running" and (seen_running or len(polls) >= 2 or max_wait_seconds <= 0):
                break
            if elapsed >= max_wait_seconds:
                timed_out = state == "Running"
                break
            sleep_for = min(float(poll_seconds), max(0.0, max_wait_seconds - elapsed))
            if sleep_for <= 0:
                timed_out = state == "Running"
                break
            time.sleep(sleep_for)
        return {
            "key": key,
            "timed_out": timed_out,
            "final_task": task,
            "polls": polls,
        }

    def items_by_search(self, search_term: str, limit: int = 1000) -> List[Dict[str, object]]:
        items: List[Dict[str, object]] = []
        start = 0
        while True:
            payload = self._get(
                "/emby/Items",
                {
                    "Recursive": "true",
                    "SearchTerm": search_term,
                    "Fields": "Path,ProviderIds,RecursiveItemCount",
                    "StartIndex": str(start),
                    "Limit": str(limit),
                },
            )
            if not isinstance(payload, dict):
                break
            page = list(payload.get("Items") or [])
            items.extend(page)
            total = int(payload.get("TotalRecordCount") or len(items))
            if not page or len(items) >= total:
                break
            start += len(page)
        return items


def refresh_and_verify_emby_library(
    base_url: str,
    api_key: str,
    title: str,
    stale_path_prefixes: Sequence[str],
    strm_path_prefixes: Sequence[str],
    expected_strm_records: int = 0,
    expected_episode_count: int = 0,
    expected_episode_min: int = 0,
    expected_episode_max: int = 0,
    library_db_path: str = "",
    skip_refresh: bool = False,
    approve_full_library_refresh: bool = False,
    no_wait: bool = False,
    poll_seconds: float = 10.0,
    max_wait_seconds: int = 900,
    timeout: int = 20,
) -> Dict[str, object]:
    client = EmbyClient(base_url, api_key, timeout=timeout)
    blockers: List[str] = []
    warnings: List[str] = []
    normalized_strm_prefixes = _normalize_prefixes(strm_path_prefixes)
    blocked_strm_prefixes = _cloud_media_paths_forbidden_for_emby_scrape(normalized_strm_prefixes)
    non_strm_prefixes = _non_strm_side_paths_for_emby_scrape(normalized_strm_prefixes)
    if blocked_strm_prefixes:
        blockers.append("emby_strm_path_prefix_must_be_strm_side")
        warnings.append("cloud_media_paths_are_transfer_and_strm_only")
    if non_strm_prefixes:
        blockers.append("emby_strm_path_prefix_must_be_strm_side")
        warnings.append("emby_strm_path_prefixes_must_be_strm_side")
    full_refresh_requires_approval = not skip_refresh and not approve_full_library_refresh
    if full_refresh_requires_approval:
        blockers.append("emby_full_library_refresh_requires_approval")
        warnings.append("prefer_emby_media_updated_for_strm_side_refresh")
    refresh: Dict[str, object] = {
        "requested": not skip_refresh,
        "approved_full_library_refresh": approve_full_library_refresh,
    }
    if not skip_refresh and not blocked_strm_prefixes and not non_strm_prefixes and not full_refresh_requires_approval:
        result = client.refresh_library()
        refresh["request"] = result
        if not result.get("ok"):
            blockers.append("emby_refresh_request_failed")
        if no_wait:
            refresh["wait_skipped"] = True
            try:
                refresh["task"] = _summarize_task_wait({"final_task": client.task_by_key(REFRESH_LIBRARY_TASK_KEY), "polls": [], "timed_out": False})
            except Exception as exc:  # pragma: no cover - integration guard
                warnings.append(f"emby_task_check_failed:{type(exc).__name__}:{exc}")
        else:
            task = client.wait_for_task(REFRESH_LIBRARY_TASK_KEY, poll_seconds=poll_seconds, max_wait_seconds=max_wait_seconds)
            refresh["task"] = _summarize_task_wait(task)
            if task.get("timed_out"):
                blockers.append("emby_refresh_task_timeout")
    else:
        refresh["request"] = {
            "skipped": True,
            "blocked_strm_path_prefixes": blocked_strm_prefixes,
            "non_strm_path_prefixes": non_strm_prefixes,
            "reason": "full_library_refresh_requires_approval" if full_refresh_requires_approval else "",
        }
        if blocked_strm_prefixes or full_refresh_requires_approval:
            refresh["task"] = {"skipped": True}
        else:
            try:
                refresh["task"] = _summarize_task_wait({"final_task": client.task_by_key(REFRESH_LIBRARY_TASK_KEY), "polls": [], "timed_out": False})
            except Exception as exc:  # pragma: no cover - integration guard
                warnings.append(f"emby_task_check_failed:{type(exc).__name__}:{exc}")

    verification = verify_emby_library_paths(
        client,
        title=title,
        stale_path_prefixes=stale_path_prefixes,
        strm_path_prefixes=strm_path_prefixes,
        expected_strm_records=expected_strm_records,
        expected_episode_count=expected_episode_count,
        expected_episode_min=expected_episode_min,
        expected_episode_max=expected_episode_max,
        library_db_path=library_db_path,
    )
    blockers.extend(verification.get("blockers", []))
    warnings.extend(verification.get("warnings", []))
    report = {
        "mode": "emby-refresh-verify",
        "title": title,
        "ok": not blockers,
        "refresh": refresh,
        "verification": verification,
        "blockers": sorted(set(blockers)),
        "warnings": warnings,
        "safety": "Emby full-library refresh requires explicit approval and readonly verification only; prefer STRM-side Media/Updated or item refresh for normal migrations. STRM verification prefixes must be STRM-side paths. Cloud media directories are transfer and STRM-generation sources only, never scraping targets. No filesystem deletion, qBittorrent action, MoviePilot cleanup, or direct Emby database write is performed",
    }
    return report


def inspect_emby_task_status(
    base_url: str,
    api_key: str,
    task_key: str = REFRESH_LIBRARY_TASK_KEY,
    timeout: int = 20,
) -> Dict[str, object]:
    client = EmbyClient(base_url, api_key, timeout=timeout)
    tasks = client.scheduled_tasks()
    matches = _matching_tasks(tasks, task_key)
    blockers: List[str] = []
    if not matches:
        blockers.append("emby_task_not_found")
    return {
        "mode": "emby-task-status",
        "task_key": task_key,
        "ok": not blockers,
        "tasks": [_task_summary(task) for task in matches],
        "blockers": blockers,
        "warnings": [],
        "safety": "readonly Emby scheduled task status only; no refresh, cancel, filesystem, qBittorrent, MoviePilot, or Emby database write is performed",
    }


def cancel_emby_running_task(
    base_url: str,
    api_key: str,
    task_id: str = "",
    task_key: str = REFRESH_LIBRARY_TASK_KEY,
    timeout: int = 20,
) -> Dict[str, object]:
    client = EmbyClient(base_url, api_key, timeout=timeout)
    before_tasks = client.scheduled_tasks()
    matches = _matching_tasks(before_tasks, task_key)
    blockers: List[str] = []
    warnings: List[str] = []
    selected = _select_task_to_cancel(matches, task_id)
    if not matches:
        blockers.append("emby_task_not_found")
    if not selected:
        blockers.append("emby_running_task_not_found")
    elif str(selected.get("State") or "") != "Running":
        blockers.append("emby_task_not_running")
    if task_id:
        task_id_matches = [task for task in before_tasks if str(task.get("Id") or "") == str(task_id)]
        if not task_id_matches:
            blockers.append("emby_task_id_not_found")
        elif matches and selected and str(selected.get("Key") or "") != task_key:
            blockers.append("emby_task_key_mismatch")

    cancel_result: Dict[str, object] = {}
    after_tasks: List[Dict[str, object]] = []
    if not blockers and selected:
        cancel_result = client.cancel_running_task(selected.get("Id"))
        if not cancel_result.get("ok"):
            blockers.append("emby_cancel_task_failed")
        try:
            after_tasks = client.scheduled_tasks()
        except Exception as exc:  # pragma: no cover - defensive for live Emby API failures
            warnings.append(f"emby_task_status_after_cancel_failed:{type(exc).__name__}:{exc}")

    return {
        "mode": "emby-task-cancel",
        "task_key": task_key,
        "task_id": task_id,
        "ok": not blockers and bool(cancel_result),
        "selected_task": _task_summary(selected) if selected else {},
        "cancel": cancel_result,
        "before": [_task_summary(task) for task in matches],
        "after": [_task_summary(task) for task in _matching_tasks(after_tasks, task_key)] if after_tasks else [],
        "blockers": sorted(set(blockers)),
        "warnings": warnings,
        "safety": "approved Emby scheduled task cancel only; no filesystem, qBittorrent, MoviePilot, or direct Emby database write is performed",
    }


def wait_for_emby_task_and_verify_paths(
    base_url: str,
    api_key: str,
    title: str,
    stale_path_prefixes: Sequence[str],
    strm_path_prefixes: Sequence[str],
    task_key: str = REFRESH_LIBRARY_TASK_KEY,
    expected_strm_records: int = 0,
    expected_episode_count: int = 0,
    expected_episode_min: int = 0,
    expected_episode_max: int = 0,
    library_db_path: str = "",
    poll_seconds: float = 10.0,
    max_wait_seconds: int = 900,
    timeout: int = 20,
) -> Dict[str, object]:
    client = EmbyClient(base_url, api_key, timeout=timeout)
    warnings: List[str] = []
    task_wait = client.wait_for_task(task_key, poll_seconds=poll_seconds, max_wait_seconds=max_wait_seconds)
    wait_summary = _summarize_task_wait(task_wait)
    blockers: List[str] = []
    if task_wait.get("timed_out"):
        blockers.append("emby_task_wait_timeout")
    verification = verify_emby_library_paths(
        client,
        title=title,
        stale_path_prefixes=stale_path_prefixes,
        strm_path_prefixes=strm_path_prefixes,
        expected_strm_records=expected_strm_records,
        expected_episode_count=expected_episode_count,
        expected_episode_min=expected_episode_min,
        expected_episode_max=expected_episode_max,
        library_db_path=library_db_path,
    )
    blockers.extend(str(blocker) for blocker in verification.get("blockers", []) if blocker)
    warnings.extend(str(warning) for warning in verification.get("warnings", []) if warning)
    return {
        "mode": "emby-task-wait-verify",
        "title": title,
        "task_key": task_key,
        "ok": not blockers,
        "task": wait_summary,
        "verification": verification,
        "blockers": sorted(set(blockers)),
        "warnings": warnings,
        "safety": "readonly Emby task wait and library path verification only; no refresh request, cancel, filesystem deletion, qBittorrent action, MoviePilot cleanup, or direct Emby database write is performed",
    }


def render_emby_task_status_report(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    lines = [
        "# Emby Task Status",
        "",
        f"- Task key: `{report.get('task_key', '')}`",
        f"- OK: `{bool(report.get('ok'))}`",
        "- Safety: readonly scheduled task status only.",
    ]
    blockers = report.get("blockers")
    if isinstance(blockers, list) and blockers:
        lines.extend(["", "## Blockers", ""])
        lines.extend(f"- `{blocker}`" for blocker in blockers)
    tasks = report.get("tasks")
    if isinstance(tasks, list) and tasks:
        lines.extend(["", "## Tasks", "", "| Name | Id | State | Progress | Last status |", "| --- | --- | --- | ---: | --- |"])
        for task in tasks:
            if isinstance(task, dict):
                lines.append(
                    "| {name} | {task_id} | {state} | {progress} | {last_status} |".format(
                        name=_escape(str(task.get("name") or "")),
                        task_id=_escape(str(task.get("id") or "")),
                        state=_escape(str(task.get("state") or "")),
                        progress=task.get("progress") if task.get("progress") is not None else "",
                        last_status=_escape(str(task.get("last_status") or "")),
                    )
                )
    return "\n".join(lines)


def render_emby_task_wait_verify_report(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    task = report.get("task") if isinstance(report.get("task"), dict) else {}
    verification = report.get("verification") if isinstance(report.get("verification"), dict) else {}
    totals = verification.get("totals") if isinstance(verification.get("totals"), dict) else {}
    lines = [
        "# Emby Task Wait Verification",
        "",
        f"- Title: `{report.get('title', '')}`",
        f"- Task key: `{report.get('task_key', '')}`",
        f"- OK: `{bool(report.get('ok'))}`",
        f"- Task state: `{task.get('state', '')}`",
        f"- Task timed out: `{bool(task.get('timed_out'))}`",
        f"- STRM records: `{totals.get('strm_records', 0)}`",
        f"- Stale records: `{totals.get('stale_records', 0)}`",
        "- Safety: readonly task wait and path verification only.",
    ]
    blockers = report.get("blockers")
    if isinstance(blockers, list) and blockers:
        lines.extend(["", "## Blockers", ""])
        lines.extend(f"- `{blocker}`" for blocker in blockers)
    return "\n".join(lines)


def render_emby_task_cancel_report(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    selected = report.get("selected_task") if isinstance(report.get("selected_task"), dict) else {}
    cancel = report.get("cancel") if isinstance(report.get("cancel"), dict) else {}
    lines = [
        "# Emby Task Cancel",
        "",
        f"- Task key: `{report.get('task_key', '')}`",
        f"- Selected id: `{selected.get('id', '')}`",
        f"- Selected state: `{selected.get('state', '')}`",
        f"- Cancel HTTP status: `{cancel.get('http_status', '')}`",
        f"- OK: `{bool(report.get('ok'))}`",
        "- Safety: approved scheduled task cancel only.",
    ]
    blockers = report.get("blockers")
    if isinstance(blockers, list) and blockers:
        lines.extend(["", "## Blockers", ""])
        lines.extend(f"- `{blocker}`" for blocker in blockers)
    return "\n".join(lines)


def notify_and_verify_emby_media_updated(
    base_url: str,
    api_key: str,
    title: str,
    updated_paths: Sequence[str],
    stale_path_prefixes: Sequence[str],
    strm_path_prefixes: Sequence[str],
    update_type: str = "Created",
    expected_strm_records: int = 0,
    expected_episode_count: int = 0,
    expected_episode_min: int = 0,
    expected_episode_max: int = 0,
    library_db_path: str = "",
    verify_poll_seconds: float = 0.0,
    verify_max_wait_seconds: int = 0,
    timeout: int = 20,
) -> Dict[str, object]:
    client = EmbyClient(base_url, api_key, timeout=timeout)
    blockers: List[str] = []
    warnings: List[str] = []
    normalized_updated_paths = _normalize_prefixes(updated_paths)
    if not normalized_updated_paths:
        blockers.append("emby_updated_path_required")
    blocked_updated_paths = _cloud_media_paths_forbidden_for_emby_scrape(normalized_updated_paths)
    non_strm_updated_paths = _non_strm_side_paths_for_emby_scrape(normalized_updated_paths)
    if blocked_updated_paths:
        blockers.append("emby_updated_path_must_be_strm_side")
        warnings.append("cloud_media_paths_are_transfer_and_strm_only")
    if non_strm_updated_paths:
        blockers.append("emby_updated_path_must_be_strm_side")
        warnings.append("emby_updated_paths_must_be_strm_side")
    normalized_strm_prefixes = _normalize_prefixes(strm_path_prefixes)
    blocked_strm_prefixes = _cloud_media_paths_forbidden_for_emby_scrape(normalized_strm_prefixes)
    non_strm_prefixes = _non_strm_side_paths_for_emby_scrape(normalized_strm_prefixes)
    if blocked_strm_prefixes:
        blockers.append("emby_strm_path_prefix_must_be_strm_side")
        warnings.append("cloud_media_paths_are_transfer_and_strm_only")
    if non_strm_prefixes:
        blockers.append("emby_strm_path_prefix_must_be_strm_side")
        warnings.append("emby_strm_path_prefixes_must_be_strm_side")
    notify = {"requested": bool(normalized_updated_paths), "update_type": update_type, "paths": normalized_updated_paths}
    if normalized_updated_paths and not blocked_updated_paths and not non_strm_updated_paths and not blocked_strm_prefixes and not non_strm_prefixes:
        result = client.notify_media_updated(normalized_updated_paths, update_type=update_type)
        notify["request"] = result
        if not result.get("ok"):
            blockers.append("emby_media_updated_request_failed")
    else:
        notify["request"] = {
            "skipped": True,
            "blocked_paths": blocked_updated_paths,
            "non_strm_paths": non_strm_updated_paths,
            "blocked_strm_path_prefixes": blocked_strm_prefixes,
            "non_strm_path_prefixes": non_strm_prefixes,
        }

    verification_wait = _poll_emby_path_verification(
        client,
        title=title,
        stale_path_prefixes=stale_path_prefixes,
        strm_path_prefixes=strm_path_prefixes,
        expected_strm_records=expected_strm_records,
        expected_episode_count=expected_episode_count,
        expected_episode_min=expected_episode_min,
        expected_episode_max=expected_episode_max,
        library_db_path=library_db_path,
        poll_seconds=verify_poll_seconds,
        max_wait_seconds=verify_max_wait_seconds,
    )
    verification = verification_wait["final_verification"]
    blockers.extend(verification.get("blockers", []))
    warnings.extend(verification.get("warnings", []))
    return {
        "mode": "emby-media-updated",
        "title": title,
        "ok": not blockers,
        "notify": notify,
        "verification": verification,
        "verification_wait": verification_wait,
        "blockers": sorted(set(blockers)),
        "warnings": warnings,
        "safety": "Emby media-updated notification and readonly verification only; updated paths must be STRM-side paths. Cloud media directories are transfer and STRM-generation sources only, never scraping targets. No filesystem deletion, qBittorrent action, MoviePilot cleanup, full-library scan request, or direct Emby database write is performed",
    }


def refresh_and_verify_emby_item(
    base_url: str,
    api_key: str,
    title: str,
    item_id: str,
    stale_path_prefixes: Sequence[str],
    strm_path_prefixes: Sequence[str],
    recursive: bool = True,
    metadata_refresh_mode: str = "Default",
    image_refresh_mode: str = "Default",
    replace_all_metadata: bool = False,
    replace_all_images: bool = False,
    expected_strm_records: int = 0,
    expected_episode_count: int = 0,
    expected_episode_min: int = 0,
    expected_episode_max: int = 0,
    library_db_path: str = "",
    timeout: int = 20,
) -> Dict[str, object]:
    client = EmbyClient(base_url, api_key, timeout=timeout)
    blockers: List[str] = []
    warnings: List[str] = []
    normalized_strm_prefixes = _normalize_prefixes(strm_path_prefixes)
    blocked_strm_prefixes = _cloud_media_paths_forbidden_for_emby_scrape(normalized_strm_prefixes)
    non_strm_prefixes = _non_strm_side_paths_for_emby_scrape(normalized_strm_prefixes)
    if blocked_strm_prefixes:
        blockers.append("emby_strm_path_prefix_must_be_strm_side")
        warnings.append("cloud_media_paths_are_transfer_and_strm_only")
    if non_strm_prefixes:
        blockers.append("emby_strm_path_prefix_must_be_strm_side")
        warnings.append("emby_strm_path_prefixes_must_be_strm_side")
    refresh = {
        "requested": bool(item_id),
        "item_id": item_id,
        "recursive": recursive,
        "metadata_refresh_mode": metadata_refresh_mode,
        "image_refresh_mode": image_refresh_mode,
        "replace_all_metadata": replace_all_metadata,
        "replace_all_images": replace_all_images,
    }
    item_probe: Dict[str, object] = {"skipped": True}
    if not item_id:
        blockers.append("emby_item_id_required")
        refresh["request"] = {"skipped": True}
    elif blocked_strm_prefixes or non_strm_prefixes:
        refresh["request"] = {
            "skipped": True,
            "blocked_strm_path_prefixes": blocked_strm_prefixes,
            "non_strm_path_prefixes": non_strm_prefixes,
        }
    else:
        try:
            item_payload = client.item(item_id)
        except Exception as exc:  # pragma: no cover - defensive for live Emby API failures
            item_payload = {}
            blockers.append("emby_item_path_probe_failed")
            warnings.append(f"emby_item_path_probe_failed:{type(exc).__name__}:{exc}")
        item_path = str(item_payload.get("Path") or item_payload.get("PathInfo") or "").rstrip("/")
        item_probe = {
            "skipped": False,
            "id": str(item_payload.get("Id") or item_id),
            "name": str(item_payload.get("Name") or ""),
            "type": str(item_payload.get("Type") or ""),
            "path": item_path,
        }
        if item_path and cloud_media_paths([item_path]):
            blockers.append("emby_item_path_must_be_strm_side")
            warnings.append("cloud_media_paths_are_transfer_and_strm_only")
        elif item_path and non_strm_side_paths([item_path]):
            blockers.append("emby_item_path_must_be_strm_side")
            warnings.append("emby_item_path_must_be_strm_side")
        elif not item_path:
            warnings.append("emby_item_path_unavailable")

    if "request" not in refresh and not blockers:
        result = client.refresh_item(
            item_id,
            recursive=recursive,
            metadata_refresh_mode=metadata_refresh_mode,
            image_refresh_mode=image_refresh_mode,
            replace_all_metadata=replace_all_metadata,
            replace_all_images=replace_all_images,
        )
        refresh["request"] = result
        if not result.get("ok"):
            blockers.append("emby_item_refresh_request_failed")
    elif "request" not in refresh:
        refresh["request"] = {"skipped": True, "item_probe": item_probe}

    verification = verify_emby_library_paths(
        client,
        title=title,
        stale_path_prefixes=stale_path_prefixes,
        strm_path_prefixes=strm_path_prefixes,
        expected_strm_records=expected_strm_records,
        expected_episode_count=expected_episode_count,
        expected_episode_min=expected_episode_min,
        expected_episode_max=expected_episode_max,
        library_db_path=library_db_path,
    )
    blockers.extend(verification.get("blockers", []))
    warnings.extend(verification.get("warnings", []))
    return {
        "mode": "emby-item-refresh-verify",
        "title": title,
        "ok": not blockers,
        "refresh": refresh,
        "item_probe": item_probe,
        "verification": verification,
        "blockers": sorted(set(blockers)),
        "warnings": warnings,
        "safety": "Emby item refresh request and readonly verification only; verification prefixes must be STRM-side paths. Cloud media directories are transfer and STRM-generation sources only, never scraping targets. No filesystem deletion, qBittorrent action, MoviePilot cleanup, full-library scan request, or direct Emby database write is performed",
    }


def verify_emby_library_paths(
    client: EmbyClient,
    title: str,
    stale_path_prefixes: Sequence[str],
    strm_path_prefixes: Sequence[str],
    expected_strm_records: int = 0,
    expected_episode_count: int = 0,
    expected_episode_min: int = 0,
    expected_episode_max: int = 0,
    library_db_path: str = "",
) -> Dict[str, object]:
    if library_db_path:
        return _verify_emby_paths_from_db(
            library_db_path,
            title=title,
            stale_path_prefixes=stale_path_prefixes,
            strm_path_prefixes=strm_path_prefixes,
            expected_strm_records=expected_strm_records,
            expected_episode_count=expected_episode_count,
            expected_episode_min=expected_episode_min,
            expected_episode_max=expected_episode_max,
        )
    items = client.items_by_search(title)
    report = _build_path_verification(
        method="emby_api_search",
        title=title,
        stale_path_prefixes=stale_path_prefixes,
        strm_path_prefixes=strm_path_prefixes,
        stale_rows=_rows_for_prefixes(items, stale_path_prefixes),
        strm_rows=_rows_for_prefixes(items, strm_path_prefixes),
        expected_strm_records=expected_strm_records,
        expected_episode_count=expected_episode_count,
        expected_episode_min=expected_episode_min,
        expected_episode_max=expected_episode_max,
    )
    report["warnings"].append("emby_api_search_may_hide_duplicate_versions; set EMBY_LIBRARY_DB_PATH for exact local verification")
    return report


def _poll_emby_path_verification(
    client: EmbyClient,
    *,
    title: str,
    stale_path_prefixes: Sequence[str],
    strm_path_prefixes: Sequence[str],
    expected_strm_records: int,
    expected_episode_count: int,
    expected_episode_min: int,
    expected_episode_max: int,
    library_db_path: str,
    poll_seconds: float,
    max_wait_seconds: int,
) -> Dict[str, object]:
    started = time.monotonic()
    attempts: List[Dict[str, object]] = []
    final_verification: Dict[str, object] = {}
    timed_out = False
    while True:
        verification = verify_emby_library_paths(
            client,
            title=title,
            stale_path_prefixes=stale_path_prefixes,
            strm_path_prefixes=strm_path_prefixes,
            expected_strm_records=expected_strm_records,
            expected_episode_count=expected_episode_count,
            expected_episode_min=expected_episode_min,
            expected_episode_max=expected_episode_max,
            library_db_path=library_db_path,
        )
        final_verification = verification
        attempts.append(_verification_attempt_summary(verification))
        if not verification.get("blockers"):
            break
        elapsed = time.monotonic() - started
        if poll_seconds <= 0 or max_wait_seconds <= 0:
            break
        if elapsed >= max_wait_seconds:
            timed_out = True
            break
        time.sleep(min(float(poll_seconds), max(0.0, max_wait_seconds - elapsed)))
    return {
        "requested": bool(poll_seconds > 0 and max_wait_seconds > 0),
        "poll_seconds": poll_seconds,
        "max_wait_seconds": max_wait_seconds,
        "attempt_count": len(attempts),
        "timed_out": timed_out,
        "attempts": attempts,
        "final_verification": final_verification,
    }


def _verification_attempt_summary(verification: Dict[str, object]) -> Dict[str, object]:
    totals = verification.get("totals") if isinstance(verification.get("totals"), dict) else {}
    strm = verification.get("strm") if isinstance(verification.get("strm"), dict) else {}
    return {
        "ok": not verification.get("blockers"),
        "blockers": list(verification.get("blockers") or []),
        "strm_records": int(totals.get("strm_records") or 0),
        "stale_records": int(totals.get("stale_records") or 0),
        "episode_count": int(strm.get("episode_count") or 0),
        "episode_min": strm.get("episode_min"),
        "episode_max": strm.get("episode_max"),
    }


def render_emby_media_updated_report(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    notify = report.get("notify") if isinstance(report.get("notify"), dict) else {}
    request = notify.get("request") if isinstance(notify.get("request"), dict) else {}
    verification = report.get("verification") if isinstance(report.get("verification"), dict) else {}
    totals = verification.get("totals") if isinstance(verification.get("totals"), dict) else {}
    strm = verification.get("strm") if isinstance(verification.get("strm"), dict) else {}
    lines = [
        "# Emby Media Updated",
        "",
        f"- Title: `{report.get('title', '')}`",
        f"- OK: `{bool(report.get('ok'))}`",
        f"- Update type: `{notify.get('update_type', '')}`",
        f"- Updated paths: `{len(notify.get('paths') or [])}`",
        f"- Notify HTTP status: `{request.get('http_status', '')}`",
        f"- Verification method: `{verification.get('method', '')}`",
        f"- Stale path records: `{totals.get('stale_records', 0)}`",
        f"- STRM records: `{totals.get('strm_records', 0)}`",
        f"- STRM episode count: `{strm.get('episode_count', 0)}`",
        f"- STRM episode range: `{strm.get('episode_min', '')}-{strm.get('episode_max', '')}`",
        f"- STRM missing: `{strm.get('missing_in_range', [])}`",
        "- Safety: Emby media-updated notification and readonly verification only; no full-library scan or deletion is requested.",
    ]
    blockers = report.get("blockers")
    if isinstance(blockers, list) and blockers:
        lines.extend(["", "## Blockers", ""])
        lines.extend(f"- `{blocker}`" for blocker in blockers)
    warnings = report.get("warnings")
    if isinstance(warnings, list) and warnings:
        lines.extend(["", "## Warnings", ""])
        lines.extend(f"- `{warning}`" for warning in warnings)
    return "\n".join(lines)


def render_emby_item_refresh_report(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    refresh = report.get("refresh") if isinstance(report.get("refresh"), dict) else {}
    request = refresh.get("request") if isinstance(refresh.get("request"), dict) else {}
    verification = report.get("verification") if isinstance(report.get("verification"), dict) else {}
    totals = verification.get("totals") if isinstance(verification.get("totals"), dict) else {}
    strm = verification.get("strm") if isinstance(verification.get("strm"), dict) else {}
    lines = [
        "# Emby Item Refresh Verification",
        "",
        f"- Title: `{report.get('title', '')}`",
        f"- OK: `{bool(report.get('ok'))}`",
        f"- Item id: `{refresh.get('item_id', '')}`",
        f"- Recursive: `{bool(refresh.get('recursive'))}`",
        f"- Metadata mode: `{refresh.get('metadata_refresh_mode', '')}`",
        f"- Image mode: `{refresh.get('image_refresh_mode', '')}`",
        f"- Refresh HTTP status: `{request.get('http_status', '')}`",
        f"- Verification method: `{verification.get('method', '')}`",
        f"- Stale path records: `{totals.get('stale_records', 0)}`",
        f"- STRM records: `{totals.get('strm_records', 0)}`",
        f"- STRM episode count: `{strm.get('episode_count', 0)}`",
        f"- STRM episode range: `{strm.get('episode_min', '')}-{strm.get('episode_max', '')}`",
        f"- STRM missing: `{strm.get('missing_in_range', [])}`",
        "- Safety: Emby item refresh and readonly verification only; no deletion is requested.",
    ]
    blockers = report.get("blockers")
    if isinstance(blockers, list) and blockers:
        lines.extend(["", "## Blockers", ""])
        lines.extend(f"- `{blocker}`" for blocker in blockers)
    warnings = report.get("warnings")
    if isinstance(warnings, list) and warnings:
        lines.extend(["", "## Warnings", ""])
        lines.extend(f"- `{warning}`" for warning in warnings)
    return "\n".join(lines)


def render_emby_refresh_verify_report(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    refresh = report.get("refresh") if isinstance(report.get("refresh"), dict) else {}
    task = refresh.get("task") if isinstance(refresh.get("task"), dict) else {}
    verification = report.get("verification") if isinstance(report.get("verification"), dict) else {}
    totals = verification.get("totals") if isinstance(verification.get("totals"), dict) else {}
    strm = verification.get("strm") if isinstance(verification.get("strm"), dict) else {}
    lines = [
        "# Emby Refresh Verification",
        "",
        f"- Title: `{report.get('title', '')}`",
        f"- OK: `{bool(report.get('ok'))}`",
        f"- Refresh requested: `{bool(refresh.get('requested'))}`",
        f"- Refresh task state: `{task.get('state', '')}`",
        f"- Refresh last status: `{task.get('last_status', '')}`",
        f"- Verification method: `{verification.get('method', '')}`",
        f"- Stale path records: `{totals.get('stale_records', 0)}`",
        f"- STRM records: `{totals.get('strm_records', 0)}`",
        f"- STRM episode count: `{strm.get('episode_count', 0)}`",
        f"- STRM episode range: `{strm.get('episode_min', '')}-{strm.get('episode_max', '')}`",
        f"- STRM missing: `{strm.get('missing_in_range', [])}`",
        "- Safety: Emby refresh and readonly verification only; no files or Emby database rows are deleted.",
    ]
    blockers = report.get("blockers")
    if isinstance(blockers, list) and blockers:
        lines.extend(["", "## Blockers", ""])
        lines.extend(f"- `{blocker}`" for blocker in blockers)
    warnings = report.get("warnings")
    if isinstance(warnings, list) and warnings:
        lines.extend(["", "## Warnings", ""])
        lines.extend(f"- `{warning}`" for warning in warnings)

    stale = verification.get("stale_paths")
    if isinstance(stale, list) and stale:
        lines.extend(["", "## Stale Paths", "", "| Prefix | Records | Sample |", "| --- | ---: | --- |"])
        for item in stale:
            if isinstance(item, dict):
                lines.append(f"| {_escape(str(item.get('prefix') or ''))} | {item.get('record_count', 0)} | {_escape(str(item.get('sample_path') or ''))} |")
    strm_paths = verification.get("strm_paths")
    if isinstance(strm_paths, list) and strm_paths:
        lines.extend(["", "## STRM Paths", "", "| Prefix | Records | Episodes | Missing | Sample |", "| --- | ---: | ---: | --- | --- |"])
        for item in strm_paths:
            if isinstance(item, dict):
                lines.append(
                    "| {prefix} | {records} | {episodes} | {missing} | {sample} |".format(
                        prefix=_escape(str(item.get("prefix") or "")),
                        records=item.get("record_count", 0),
                        episodes=item.get("episode_count", 0),
                        missing=_escape(str(item.get("missing_in_range", []))),
                        sample=_escape(str(item.get("sample_path") or "")),
                    )
                )
    return "\n".join(lines)


def delete_stale_emby_paths(
    base_url: str,
    api_key: str,
    title: str,
    stale_path_prefixes: Sequence[str],
    strm_path_prefixes: Sequence[str],
    stale_host_prefix: str = "",
    delete_scope: str = "root",
    allow_season_duplicate_replacement: bool = False,
    strm_filesystem_roots: Sequence[str] = (),
    required_target_prefix: str = "",
    forbidden_target_prefixes: Sequence[str] = (),
    expected_episode_count: int = 0,
    expected_episode_min: int = 0,
    expected_episode_max: int = 0,
    library_db_path: str = "",
    timeout: int = 20,
) -> Dict[str, object]:
    client = EmbyClient(base_url, api_key, timeout=timeout)
    normalized_delete_scope = str(delete_scope or "root").strip().lower()
    strm_filesystem_verification: Dict[str, object] = {"skipped": True}
    allow_missing_strm_db_replacement = False
    if allow_season_duplicate_replacement:
        strm_filesystem_verification = verify_strm_paths(
            title=title,
            strm_roots=strm_filesystem_roots,
            expected_episode_count=expected_episode_count,
            expected_episode_min=expected_episode_min,
            expected_episode_max=expected_episode_max,
            required_target_prefix=required_target_prefix,
            forbidden_target_prefixes=forbidden_target_prefixes,
        )
        allow_missing_strm_db_replacement = (
            normalized_delete_scope == "season"
            and bool(strm_filesystem_roots)
            and bool(expected_episode_count)
            and bool(expected_episode_min)
            and bool(expected_episode_max)
            and bool(strm_filesystem_verification.get("ok"))
        )
    pre_delete_verification = verify_emby_library_paths(
        client,
        title=title,
        stale_path_prefixes=stale_path_prefixes,
        strm_path_prefixes=strm_path_prefixes,
        expected_episode_count=expected_episode_count,
        expected_episode_min=expected_episode_min,
        expected_episode_max=expected_episode_max,
        library_db_path=library_db_path,
    )
    blockers: List[str] = []
    warnings: List[str] = list(pre_delete_verification.get("warnings", [])) if isinstance(pre_delete_verification.get("warnings"), list) else []
    if allow_missing_strm_db_replacement:
        warnings.append("emby_strm_db_verification_deferred_until_after_stale_season_delete")
    allowed_pre_delete_blockers = {"emby_stale_path_records_present"}
    if allow_missing_strm_db_replacement:
        allowed_pre_delete_blockers.update(_MISSING_STRM_DB_REPLACEMENT_BLOCKERS)
    verification_blockers = [
        str(blocker)
        for blocker in pre_delete_verification.get("blockers", [])
        if blocker not in allowed_pre_delete_blockers
    ] if isinstance(pre_delete_verification.get("blockers"), list) else []
    blockers.extend(verification_blockers)
    if not stale_path_prefixes:
        blockers.append("stale_path_prefix_required")
    if not strm_path_prefixes:
        blockers.append("strm_path_prefix_required")
    if not library_db_path:
        blockers.append("library_db_required_for_stale_delete")
    if not stale_host_prefix:
        blockers.append("stale_host_prefix_required")
    if normalized_delete_scope not in {"root", "season"}:
        blockers.append("delete_scope_not_supported")
    if allow_season_duplicate_replacement:
        if normalized_delete_scope != "season":
            blockers.append("season_duplicate_replacement_requires_season_scope")
        if not strm_filesystem_roots:
            blockers.append("strm_filesystem_root_required")
        if not (expected_episode_count and expected_episode_min and expected_episode_max):
            blockers.append("expected_episode_bounds_required")
        if not strm_filesystem_verification.get("ok"):
            blockers.append("strm_filesystem_replacement_not_verified")

    stale_rows = _db_rows_for_prefixes_path(library_db_path, stale_path_prefixes) if library_db_path else []
    root_rows = _stale_delete_rows(stale_rows, stale_path_prefixes, normalized_delete_scope)
    if not root_rows:
        blockers.append("stale_root_item_not_found")
    if normalized_delete_scope == "season":
        if any(not _is_season_path_prefix(prefix) for prefix in _normalize_prefixes(stale_path_prefixes)):
            blockers.append("season_stale_path_prefix_required")
        if any(_looks_like_series_row(row) for row in root_rows):
            blockers.append("season_scope_refuses_series_root")
    if len(root_rows) != len({str(row.get("path") or "").rstrip("/") for row in root_rows}):
        blockers.append("duplicate_stale_root_items")

    host_checks = [_stale_host_check(prefix, stale_path_prefixes, stale_host_prefix) for prefix in _normalize_prefixes(stale_path_prefixes)]
    if any(check.get("blocked") for check in host_checks):
        blockers.append("stale_host_path_check_failed")
    if any(check.get("exists") for check in host_checks):
        blockers.append("stale_host_path_still_exists")

    delete_results: List[Dict[str, object]] = []
    if not blockers:
        for row in root_rows:
            result = client.delete_item(row.get("id"))
            delete_results.append(
                {
                    "id": row.get("id"),
                    "path": row.get("path"),
                    "name": row.get("name"),
                    "http_status": result.get("http_status"),
                    "ok": bool(result.get("ok")),
                    "response": result.get("response"),
                }
            )
        if any(not item.get("ok") for item in delete_results):
            blockers.append("emby_delete_item_failed")

    final_verification = pre_delete_verification
    if delete_results and not blockers:
        final_verification = verify_emby_library_paths(
            client,
            title=title,
            stale_path_prefixes=stale_path_prefixes,
            strm_path_prefixes=strm_path_prefixes,
            expected_episode_count=expected_episode_count,
            expected_episode_min=expected_episode_min,
            expected_episode_max=expected_episode_max,
            library_db_path=library_db_path,
        )
        allowed_final_blockers = _MISSING_STRM_DB_REPLACEMENT_BLOCKERS if allow_missing_strm_db_replacement else set()
        blockers.extend(str(blocker) for blocker in final_verification.get("blockers", []) if blocker and blocker not in allowed_final_blockers)
        warnings.extend(str(warning) for warning in final_verification.get("warnings", []) if warning)

    return {
        "mode": "emby-delete-stale-paths",
        "title": title,
        "ok": not blockers and bool(delete_results),
        "delete_scope": normalized_delete_scope,
        "allow_season_duplicate_replacement": allow_season_duplicate_replacement,
        "allow_missing_strm_db_replacement": allow_missing_strm_db_replacement,
        "pre_delete_verification": pre_delete_verification,
        "verification": final_verification,
        "strm_filesystem_verification": strm_filesystem_verification,
        "stale_rows_count": len(stale_rows),
        "root_items": root_rows,
        "host_checks": host_checks,
        "delete_results": delete_results,
        "blockers": sorted(set(blockers)),
        "warnings": warnings,
        "safety": "approved Emby item delete only for stale root/season items whose host paths no longer exist and whose STRM replacement verifies complete; no filesystem, qBittorrent, MoviePilot, or direct database write is performed",
    }


def render_emby_delete_stale_paths_report(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    verification = report.get("verification") if isinstance(report.get("verification"), dict) else {}
    totals = verification.get("totals") if isinstance(verification.get("totals"), dict) else {}
    lines = [
        "# Emby Stale Path Delete",
        "",
        f"- Title: `{report.get('title', '')}`",
        f"- OK: `{bool(report.get('ok'))}`",
        f"- Delete scope: `{report.get('delete_scope', 'root')}`",
        f"- Duplicate season replacement: `{bool(report.get('allow_season_duplicate_replacement'))}`",
        f"- Stale rows before delete: `{report.get('stale_rows_count', 0)}`",
        f"- Root items deleted: `{len(report.get('delete_results', [])) if isinstance(report.get('delete_results'), list) else 0}`",
        f"- STRM records: `{totals.get('strm_records', 0)}`",
        "- Safety: approved Emby item delete only; no files, qB, MP, or Emby database rows are modified directly.",
    ]
    blockers = report.get("blockers")
    if isinstance(blockers, list) and blockers:
        lines.extend(["", "## Blockers", ""])
        lines.extend(f"- `{blocker}`" for blocker in blockers)
    return "\n".join(lines)


_MISSING_STRM_DB_REPLACEMENT_BLOCKERS = {
    "emby_strm_records_missing",
    "emby_strm_record_count_mismatch",
    "emby_strm_episode_count_mismatch",
    "emby_strm_episode_min_mismatch",
    "emby_strm_episode_max_mismatch",
}


def fetch_emby_evidence(base_url: str, api_key: str) -> List[EmbyEvidence]:
    client = EmbyClient(base_url, api_key)
    evidence: List[EmbyEvidence] = []
    for item in client.series_items():
        evidence.append(
            EmbyEvidence(
                name=str(item.get("Name") or ""),
                item_id=str(item.get("Id") or ""),
                path=str(item.get("Path") or ""),
                episode_count=int(item.get("RecursiveItemCount") or item.get("ChildCount") or 0),
                matched=False,
            )
        )
    return evidence


def match_emby(series: FileSystemSeries, items: List[EmbyEvidence]) -> Optional[EmbyEvidence]:
    series_path = series.path.rstrip("/")
    best: Optional[EmbyEvidence] = None
    best_score = 0
    for item in items:
        item_path = item.path.rstrip("/")
        score = 0
        if item_path and (series_path == item_path or series_path.startswith(item_path + "/") or item_path.startswith(series_path + "/")):
            score = 100
        elif item.name and item.name.lower() in series.title.lower():
            score = 35
        elif series.title.lower() in item.name.lower():
            score = 30
        if score > best_score:
            best_score = score
            best = item
    if best:
        return EmbyEvidence(
            name=best.name,
            item_id=best.item_id,
            path=best.path,
            episode_count=best.episode_count,
            matched=True,
        )
    return None


def _verify_emby_paths_from_db(
    library_db_path: str,
    title: str,
    stale_path_prefixes: Sequence[str],
    strm_path_prefixes: Sequence[str],
    expected_strm_records: int,
    expected_episode_count: int,
    expected_episode_min: int,
    expected_episode_max: int,
) -> Dict[str, object]:
    db_path = Path(library_db_path)
    if not db_path.exists():
        return {
            "method": "sqlite_library_db",
            "title": title,
            "library_db_path": library_db_path,
            "stale_paths": [],
            "strm_paths": [],
            "strm": _episode_summary([]),
            "totals": {"stale_records": 0, "strm_records": 0},
            "blockers": ["emby_library_db_not_found"],
            "warnings": [],
        }
    connection = sqlite3.connect(_sqlite_readonly_uri(db_path), uri=True)
    connection.row_factory = sqlite3.Row
    try:
        stale_rows = _db_rows_for_prefixes(connection, stale_path_prefixes)
        strm_rows = _db_rows_for_prefixes(connection, strm_path_prefixes)
    finally:
        connection.close()
    report = _build_path_verification(
        method="sqlite_library_db",
        title=title,
        stale_path_prefixes=stale_path_prefixes,
        strm_path_prefixes=strm_path_prefixes,
        stale_rows=stale_rows,
        strm_rows=strm_rows,
        expected_strm_records=expected_strm_records,
        expected_episode_count=expected_episode_count,
        expected_episode_min=expected_episode_min,
        expected_episode_max=expected_episode_max,
    )
    report["library_db_path"] = library_db_path
    return report


def _db_rows_for_prefixes(connection: sqlite3.Connection, prefixes: Sequence[str]) -> List[Dict[str, object]]:
    rows: List[Dict[str, object]] = []
    for prefix in _normalize_prefixes(prefixes):
        for row in connection.execute(
            """
            SELECT Id, type, Name, SeriesName, Path, IndexNumber, ParentIndexNumber
            FROM MediaItems
            WHERE Path LIKE ?
            ORDER BY ParentIndexNumber, IndexNumber, Path
            """,
            (prefix + "%",),
        ):
            rows.append(
                {
                    "id": row["Id"],
                    "type": row["type"],
                    "name": row["Name"],
                    "series_name": row["SeriesName"],
                    "path": row["Path"],
                    "index_number": row["IndexNumber"],
                    "parent_index_number": row["ParentIndexNumber"],
                }
            )
    return rows


def _db_rows_for_prefixes_path(library_db_path: str, prefixes: Sequence[str]) -> List[Dict[str, object]]:
    db_path = Path(library_db_path)
    if not db_path.exists():
        return []
    connection = sqlite3.connect(_sqlite_readonly_uri(db_path), uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return _db_rows_for_prefixes(connection, prefixes)
    finally:
        connection.close()


def _rows_for_prefixes(items: Sequence[Dict[str, object]], prefixes: Sequence[str]) -> List[Dict[str, object]]:
    normalized = _normalize_prefixes(prefixes)
    rows: List[Dict[str, object]] = []
    for item in items:
        path = str(item.get("Path") or "")
        if any(path.startswith(prefix) for prefix in normalized):
            rows.append(
                {
                    "id": item.get("Id"),
                    "type": item.get("Type"),
                    "name": item.get("Name"),
                    "series_name": item.get("SeriesName"),
                    "path": path,
                    "index_number": item.get("IndexNumber"),
                    "parent_index_number": item.get("ParentIndexNumber"),
                }
            )
    return rows


def _build_path_verification(
    method: str,
    title: str,
    stale_path_prefixes: Sequence[str],
    strm_path_prefixes: Sequence[str],
    stale_rows: Sequence[Dict[str, object]],
    strm_rows: Sequence[Dict[str, object]],
    expected_strm_records: int,
    expected_episode_count: int,
    expected_episode_min: int,
    expected_episode_max: int,
) -> Dict[str, object]:
    blockers: List[str] = []
    warnings: List[str] = []
    stale_paths = [_prefix_summary(prefix, stale_rows) for prefix in _normalize_prefixes(stale_path_prefixes)]
    normalized_strm_prefixes = _normalize_prefixes(strm_path_prefixes)
    strm_paths = [_prefix_summary(prefix, strm_rows) for prefix in normalized_strm_prefixes]
    stale_count = len(stale_rows)
    strm_count = len(strm_rows)
    episodes = _episode_numbers_from_rows(strm_rows)
    strm = _episode_summary(episodes)
    blocked_strm_prefixes = _cloud_media_paths_forbidden_for_emby_scrape(normalized_strm_prefixes)
    non_strm_prefixes = _non_strm_side_paths_for_emby_scrape(normalized_strm_prefixes)
    if blocked_strm_prefixes:
        blockers.append("emby_strm_path_prefix_must_be_strm_side")
        warnings.append("cloud_media_paths_are_transfer_and_strm_only")
    if non_strm_prefixes:
        blockers.append("emby_strm_path_prefix_must_be_strm_side")
        warnings.append("emby_strm_path_prefixes_must_be_strm_side")
    if stale_count:
        blockers.append("emby_stale_path_records_present")
    if strm_path_prefixes and strm_count == 0:
        blockers.append("emby_strm_records_missing")
    if expected_strm_records and strm_count != expected_strm_records:
        blockers.append("emby_strm_record_count_mismatch")
    if expected_episode_count and strm["episode_count"] != expected_episode_count:
        blockers.append("emby_strm_episode_count_mismatch")
    if expected_episode_min and strm["episode_min"] != expected_episode_min:
        blockers.append("emby_strm_episode_min_mismatch")
    if expected_episode_max and strm["episode_max"] != expected_episode_max:
        blockers.append("emby_strm_episode_max_mismatch")
    if strm["missing_in_range"]:
        blockers.append("emby_strm_episode_gap_detected")
    return {
        "method": method,
        "title": title,
        "stale_paths": stale_paths,
        "strm_paths": strm_paths,
        "strm": strm,
        "totals": {"stale_records": stale_count, "strm_records": strm_count},
        "blocked_strm_path_prefixes": blocked_strm_prefixes,
        "non_strm_path_prefixes": non_strm_prefixes,
        "blockers": sorted(set(blockers)),
        "warnings": warnings,
    }


def _prefix_summary(prefix: str, rows: Sequence[Dict[str, object]]) -> Dict[str, object]:
    matched = [row for row in rows if str(row.get("path") or "").startswith(prefix)]
    episodes = _episode_numbers_from_rows(matched)
    summary = _episode_summary(episodes)
    return {
        "prefix": prefix,
        "record_count": len(matched),
        "episode_count": summary["episode_count"],
        "episode_min": summary["episode_min"],
        "episode_max": summary["episode_max"],
        "missing_in_range": summary["missing_in_range"],
        "sample_path": str(matched[0].get("path") or "") if matched else "",
    }


def _episode_numbers_from_rows(rows: Sequence[Dict[str, object]]) -> List[int]:
    episodes = set()
    for row in rows:
        index_number = row.get("index_number")
        if index_number is not None and _looks_like_episode_row(row):
            try:
                episode = int(index_number)
            except (TypeError, ValueError):
                episode = 0
            if episode > 0:
                episodes.add(episode)
                continue
        path = str(row.get("path") or "")
        for episode in episode_signal([Path(path).name]).episodes:
            if episode > 0:
                episodes.add(episode)
    return sorted(episodes)


def _looks_like_episode_row(row: Dict[str, object]) -> bool:
    row_type = row.get("type")
    if row_type == 8 or str(row_type).lower() == "episode":
        return True
    path = str(row.get("path") or "")
    return Path(path).suffix.lower() in {".strm", ".mkv", ".mp4"}


def _episode_summary(episodes: Sequence[int]) -> Dict[str, object]:
    unique = sorted(set(item for item in episodes if item > 0))
    missing = []
    if unique:
        present = set(unique)
        missing = [item for item in range(unique[0], unique[-1] + 1) if item not in present]
    return {
        "episode_count": len(unique),
        "episode_min": min(unique) if unique else None,
        "episode_max": max(unique) if unique else None,
        "missing_in_range": missing,
        "episodes": unique,
    }


def _normalize_prefixes(prefixes: Sequence[str]) -> List[str]:
    return [prefix.rstrip("/") for prefix in prefixes if prefix]


def _cloud_media_paths_forbidden_for_emby_scrape(paths: Sequence[str]) -> List[str]:
    return cloud_media_paths(paths)


def _non_strm_side_paths_for_emby_scrape(paths: Sequence[str]) -> List[str]:
    return non_strm_side_paths(paths)


def _stale_root_rows(rows: Sequence[Dict[str, object]], stale_path_prefixes: Sequence[str]) -> List[Dict[str, object]]:
    prefixes = set(_normalize_prefixes(stale_path_prefixes))
    roots = []
    for row in rows:
        path = str(row.get("path") or "").rstrip("/")
        if path in prefixes:
            roots.append(
                {
                    "id": row.get("id"),
                    "type": row.get("type"),
                    "name": row.get("name"),
                    "path": path,
                }
            )
    return roots


def _stale_delete_rows(rows: Sequence[Dict[str, object]], stale_path_prefixes: Sequence[str], delete_scope: str) -> List[Dict[str, object]]:
    if delete_scope == "season":
        return _stale_season_rows(rows, stale_path_prefixes)
    return _stale_root_rows(rows, stale_path_prefixes)


def _stale_season_rows(rows: Sequence[Dict[str, object]], stale_path_prefixes: Sequence[str]) -> List[Dict[str, object]]:
    prefixes = set(_normalize_prefixes(stale_path_prefixes))
    roots = []
    for row in rows:
        path = str(row.get("path") or "").rstrip("/")
        if path not in prefixes:
            continue
        if not _looks_like_season_row(row):
            continue
        roots.append(
            {
                "id": row.get("id"),
                "type": row.get("type"),
                "name": row.get("name"),
                "path": path,
            }
        )
    return roots


def _is_season_path_prefix(prefix: str) -> bool:
    return bool(Path(prefix.rstrip("/")).name.lower().replace(" ", "").startswith("season"))


def _looks_like_season_row(row: Dict[str, object]) -> bool:
    row_type = row.get("type")
    if row_type == 7 or str(row_type).lower() == "season":
        return True
    path = str(row.get("path") or "")
    return _is_season_path_prefix(path)


def _looks_like_series_row(row: Dict[str, object]) -> bool:
    row_type = row.get("type")
    return row_type == 6 or str(row_type).lower() == "series"


def _stale_host_check(stale_prefix: str, stale_path_prefixes: Sequence[str], stale_host_prefix: str) -> Dict[str, object]:
    normalized_stale_host_prefix = stale_host_prefix.rstrip("/")
    normalized_stale_prefixes = _normalize_prefixes(stale_path_prefixes)
    if not normalized_stale_host_prefix:
        return {"stale_prefix": stale_prefix, "host_path": "", "exists": False, "blocked": True}
    try:
        index = normalized_stale_prefixes.index(stale_prefix)
    except ValueError:
        index = 0
    host_prefixes = [part.strip().rstrip("/") for part in normalized_stale_host_prefix.split(",") if part.strip()]
    host_prefix = host_prefixes[index] if index < len(host_prefixes) else host_prefixes[-1] if host_prefixes else ""
    if not host_prefix:
        return {"stale_prefix": stale_prefix, "host_path": "", "exists": False, "blocked": True}
    # The host path must be a direct mapping for the same stale root, not a broad parent such as /example-hlink.
    if not (Path(host_prefix).name and Path(stale_prefix).name and Path(host_prefix).name == Path(stale_prefix).name):
        return {"stale_prefix": stale_prefix, "host_path": host_prefix, "exists": False, "blocked": True}
    return {
        "stale_prefix": stale_prefix,
        "host_path": host_prefix,
        "exists": os.path.exists(host_prefix),
        "blocked": False,
    }


def _matching_tasks(tasks: Sequence[Dict[str, object]], task_key: str) -> List[Dict[str, object]]:
    if not task_key:
        return list(tasks)
    return [task for task in tasks if str(task.get("Key") or "") == task_key]


def _select_task_to_cancel(tasks: Sequence[Dict[str, object]], task_id: str = "") -> Dict[str, object]:
    if task_id:
        for task in tasks:
            if str(task.get("Id") or "") == str(task_id):
                return task
        return {}
    running = [task for task in tasks if str(task.get("State") or "") == "Running"]
    return running[0] if len(running) == 1 else {}


def _task_summary(task: Dict[str, object]) -> Dict[str, object]:
    last = task.get("LastExecutionResult") if isinstance(task.get("LastExecutionResult"), dict) else {}
    return {
        "id": task.get("Id"),
        "key": task.get("Key"),
        "name": task.get("Name"),
        "state": task.get("State"),
        "progress": task.get("CurrentProgressPercentage"),
        "last_status": last.get("Status"),
        "last_start_utc": last.get("StartTimeUtc"),
        "last_end_utc": last.get("EndTimeUtc"),
    }


def _summarize_task_wait(task_wait: Dict[str, object]) -> Dict[str, object]:
    final_task = task_wait.get("final_task") if isinstance(task_wait.get("final_task"), dict) else {}
    last = final_task.get("LastExecutionResult") if isinstance(final_task.get("LastExecutionResult"), dict) else {}
    return {
        "key": final_task.get("Key") or task_wait.get("key") or REFRESH_LIBRARY_TASK_KEY,
        "name": final_task.get("Name") or "",
        "state": final_task.get("State") or "",
        "last_status": last.get("Status"),
        "last_start_utc": last.get("StartTimeUtc"),
        "last_end_utc": last.get("EndTimeUtc"),
        "timed_out": bool(task_wait.get("timed_out")),
        "poll_count": len(task_wait.get("polls") or []),
        "polls": task_wait.get("polls") or [],
    }


def _parse_json_object(text: str) -> object:
    try:
        parsed = json.loads(text) if text else {}
    except json.JSONDecodeError:
        return {"raw": redact_sensitive_text(text)}
    return redact_sensitive_data(parsed)


def _escape(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def _url_with_query(base_url: str, query: Dict[str, str]) -> str:
    if not query:
        return base_url
    return f"{base_url}?{urllib.parse.urlencode(query)}"


def _sqlite_readonly_uri(db_path: Path) -> str:
    path = str(db_path.expanduser().resolve(strict=False))
    quoted_path = urllib.parse.quote(path, safe="/:")
    return f"file:{quoted_path}?mode=ro"
