from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Callable, Dict, List, Optional, Sequence

from .mcu_movies import classify_movie_candidate, movie_by_order
from .mv3 import (
    audit_mv3_cloud_embedded_subtitles,
    browse_mv3_cloud_folder,
    execute_mv3_movie_organize_transfer_from_browse_report,
    preview_mv3_share,
    receive_mv3_share,
)


@dataclass(frozen=True)
class MovieIngestActions:
    preview_share: Callable[..., Dict[str, object]]
    receive_share: Callable[..., Dict[str, object]]
    browse_cloud: Callable[..., Dict[str, object]]
    audit_subtitles: Callable[..., Dict[str, object]]
    organize_movie: Callable[..., Dict[str, object]]


DEFAULT_MOVIE_INGEST_ACTIONS = MovieIngestActions(
    preview_share=preview_mv3_share,
    receive_share=receive_mv3_share,
    browse_cloud=browse_mv3_cloud_folder,
    audit_subtitles=audit_mv3_cloud_embedded_subtitles,
    organize_movie=execute_mv3_movie_organize_transfer_from_browse_report,
)


def _accepts_kwarg(func: Callable[..., object], name: str) -> bool:
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == name:
            return True
    return False


def _filter_optional_kwargs(func: Callable[..., object], kwargs: Dict[str, object], optional_keys: Sequence[str]) -> Dict[str, object]:
    out = dict(kwargs)
    for key in optional_keys:
        if key in out and not _accepts_kwarg(func, key):
            if key == "auth_scheme" and out[key] == "x-api-key":
                out.pop(key, None)
            elif key in {"engines", "drive_type"} and not out[key]:
                out.pop(key, None)
            elif not _accepts_kwarg(func, key):
                out.pop(key, None)
    return out


def run_mcu_movie_ingest(
    plan: Dict[str, object],
    *,
    mv3_base_url: str,
    mv3_token: str,
    mv3_auth_scheme: str = "x-api-key",
    keyword: str = "",
    selection_index: int = 1,
    browse_index: int = 1,
    expected_resource_title: str = "",
    channels: Optional[List[str]] = None,
    engines: Optional[List[str]] = None,
    drive_type: str = "",
    staging_root: str = "/未整理/MCU",
    target_dir: str = "/已整理",
    strm_dir: str = "/strm",
    storage: str = "115-default",
    probe_binary: str = "",
    probe_timeout: int = 45,
    approve_receive: bool = False,
    approve_organize: bool = False,
    resume_staging: bool = False,
    timeout: int = 180,
    actions: MovieIngestActions = DEFAULT_MOVIE_INGEST_ACTIONS,
) -> Dict[str, object]:
    blockers: List[str] = []
    warnings: List[str] = []
    clean_channels = [str(item).strip() for item in (channels or []) if str(item).strip()]
    clean_engines = [str(item).strip() for item in (engines or []) if str(item).strip()]
    if clean_channels and clean_engines:
        blockers.append("search_channel_and_engine_mutually_exclusive")
    movie_payload = plan.get("movie") if isinstance(plan.get("movie"), dict) else {}
    order = _positive_int(movie_payload.get("order"))
    movie = movie_by_order(order)
    if movie is None:
        blockers.append("manifest_movie_not_found")
    elif _positive_int(movie_payload.get("tmdb_id")) != movie.tmdb_id:
        blockers.append("manifest_tmdb_id_mismatch")
    if not mv3_base_url or not mv3_token:
        blockers.append("mv3_configuration_required")
    if selection_index <= 0 or browse_index <= 0:
        blockers.append("selection_indexes_must_be_positive")
    if approve_organize and not approve_receive and not resume_staging:
        blockers.append("organize_requires_receive_or_resume")

    selected_keyword = str(keyword or _first_string(plan.get("search_keywords"))).strip()
    if not selected_keyword and not resume_staging:
        blockers.append("search_keyword_required")
    staging_path = _movie_staging_path(staging_root, movie) if movie else ""
    if not staging_path:
        blockers.append("staging_path_required")

    report: Dict[str, object] = {
        "mode": "mcu-movie-ingest-run",
        "ok": False,
        "dry_run": not approve_receive and not approve_organize,
        "status": "blocked",
        "movie": movie.to_dict() if movie else dict(movie_payload),
        "keyword": selected_keyword,
        "selection_index": selection_index,
        "browse_index": browse_index,
        "staging_path": staging_path,
        "target_dir": target_dir,
        "strm_dir": strm_dir,
        "storage": storage,
        "approvals": {
            "receive": approve_receive,
            "organize": approve_organize,
            "resume_staging": resume_staging,
        },
        "stages": {},
        "warnings": warnings,
        "blockers": blockers,
        "safety": _movie_ingest_safety(),
    }
    if blockers:
        return report

    preview: Dict[str, object] = {"skipped": True, "reason": "resume_staging"}
    if not resume_staging:
        preview_kwargs = _filter_optional_kwargs(
            actions.preview_share,
            {
                "base_url": mv3_base_url,
                "token": mv3_token,
                "keyword": selected_keyword,
                "selection_index": selection_index,
                "browse_limit": 1150,
                "channels": clean_channels,
                "engines": clean_engines,
                "drive_type": drive_type,
                "expected_title_contains": "",
                "expected_resource_title": expected_resource_title,
                "storage": storage,
                "timeout": timeout,
                "auth_scheme": mv3_auth_scheme,
            },
            ("engines", "drive_type", "auth_scheme"),
        )
        active_browse_cid = ""
        preview = _safe_action(
            actions.preview_share,
            **preview_kwargs,
            browse_cid=active_browse_cid,
        )
        report["stages"]["share_preview"] = preview
        nested_previews: List[Dict[str, object]] = []
        selected_item = _selected_preview_item(preview, browse_index)
        for _depth in range(3):
            if selected_item:
                break
            nested_folder = _unique_nested_preview_folder(preview)
            if not nested_folder:
                break
            active_browse_cid = str(nested_folder.get("file_id") or "")
            preview = _safe_action(
                actions.preview_share,
                **preview_kwargs,
                browse_cid=active_browse_cid,
            )
            nested_previews.append(preview)
            selected_item = _selected_preview_item(preview, browse_index)
        if nested_previews:
            report["stages"]["share_preview_nested"] = nested_previews
        if not preview.get("ok"):
            blockers.append("share_preview_failed")
            return _finalize_report(report, "blocked_share_preview", blockers, warnings)
        if len(_preview_video_items(preview)) != 1:
            blockers.append("share_preview_requires_exactly_one_feature_video")
            return _finalize_report(report, "blocked_candidate_policy", blockers, warnings)
        if not selected_item:
            blockers.append("selected_feature_video_not_found")
            return _finalize_report(report, "blocked_candidate_policy", blockers, warnings)
        preview_candidate = classify_movie_candidate(movie, selected_item)
        report["candidate"] = preview_candidate
        candidate_blockers = [
            str(blocker)
            for blocker in preview_candidate.get("blockers", [])
            if blocker != "embedded_chinese_subtitle_unverified"
        ]
        if candidate_blockers:
            blockers.extend(candidate_blockers)
            return _finalize_report(report, "blocked_candidate_policy", blockers, warnings)
        if not approve_receive:
            return _finalize_report(report, "waiting_receive_approval", blockers, warnings, ok=True)

        selected_preview_resource = preview.get("selected") if isinstance(preview.get("selected"), dict) else {}
        effective_expected_resource_title = str(
            expected_resource_title or selected_preview_resource.get("title") or ""
        ).strip()
        if not effective_expected_resource_title:
            blockers.append("preview_selected_resource_title_missing")
            return _finalize_report(report, "blocked_share_preview", blockers, warnings)
        effective_selection_index = _positive_int(preview.get("selection_index")) or selection_index

        receive_kwargs = _filter_optional_kwargs(
            actions.receive_share,
            {
                "base_url": mv3_base_url,
                "token": mv3_token,
                "keyword": selected_keyword,
                "selection_index": effective_selection_index,
                "browse_index": browse_index,
                "browse_cid": active_browse_cid,
                "browse_limit": 1150,
                "receive_all_files": False,
                "receive_selected_folder": False,
                "expected_episode_count": 0,
                "expected_episode_min": 0,
                "expected_episode_max": 0,
                "channels": clean_channels,
                "engines": clean_engines,
                "drive_type": drive_type,
                "expected_title_contains": "",
                "expected_resource_title": effective_expected_resource_title,
                "target_path": staging_path,
                "storage": storage,
                "timeout": timeout,
                "auth_scheme": mv3_auth_scheme,
            },
            ("engines", "drive_type", "auth_scheme"),
        )
        receive = _safe_action(actions.receive_share, **receive_kwargs)
        report["stages"]["share_receive"] = receive
        if not receive.get("ok"):
            blockers.append("share_receive_failed")
            return _finalize_report(report, "blocked_share_receive", blockers, warnings)

    browse_kwargs = _filter_optional_kwargs(
        actions.browse_cloud,
        {
            "base_url": mv3_base_url,
            "token": mv3_token,
            "path": staging_path,
            "storage": storage,
            "limit": 1150,
            "timeout": timeout,
            "auth_scheme": mv3_auth_scheme,
        },
        ("auth_scheme",),
    )
    browse = _safe_action(actions.browse_cloud, **browse_kwargs)
    report["stages"]["staging_browse"] = browse
    stage_videos = _cloud_video_items(browse)
    if not browse.get("ok") or len(stage_videos) != 1:
        blockers.append("staging_requires_exactly_one_feature_video")
        return _finalize_report(report, "blocked_staging_browse", blockers, warnings)
    staged_candidate = classify_movie_candidate(movie, stage_videos[0])
    staged_policy_blockers = [
        str(blocker)
        for blocker in staged_candidate.get("blockers", [])
        if blocker != "embedded_chinese_subtitle_unverified"
    ]
    if staged_policy_blockers:
        blockers.extend(staged_policy_blockers)
        return _finalize_report(report, "blocked_candidate_policy", blockers, warnings)

    subtitle_kwargs = _filter_optional_kwargs(
        actions.audit_subtitles,
        {
            "base_url": mv3_base_url,
            "token": mv3_token,
            "path": staging_path,
            "title": movie.title,
            "storage": storage,
            "expected_episode_count": 0,
            "expected_episode_min": 0,
            "expected_episode_max": 0,
            "limit": 1150,
            "timeout": timeout,
            "probe_binary": probe_binary,
            "probe_timeout": probe_timeout,
            "embedded_subtitle_policy": "required",
            "auth_scheme": mv3_auth_scheme,
        },
        ("auth_scheme",),
    )
    subtitle_audit = _safe_action(actions.audit_subtitles, **subtitle_kwargs)
    report["stages"]["embedded_subtitle_audit"] = subtitle_audit
    subtitle_blockers = _movie_subtitle_blockers(subtitle_audit)
    if subtitle_blockers:
        blockers.extend(subtitle_blockers)
        return _finalize_report(report, "blocked_embedded_chinese_subtitles", blockers, warnings)
    report["candidate"] = classify_movie_candidate(movie, stage_videos[0], chinese_subtitle_verified=True)
    if not approve_organize:
        return _finalize_report(report, "subtitle_verified_waiting_organize_approval", blockers, warnings, ok=True)

    organize_kwargs = _filter_optional_kwargs(
        actions.organize_movie,
        {
            "base_url": mv3_base_url,
            "token": mv3_token,
            "browse_report": browse,
            "target_dir": target_dir,
            "strm_dir": strm_dir,
            "tmdb_id": movie.tmdb_id,
            "mode": "move",
            "is_cloud_target": True,
            "background": False,
            "timeout": timeout,
            "auth_scheme": mv3_auth_scheme,
        },
        ("auth_scheme",),
    )
    organize = _safe_action(actions.organize_movie, **organize_kwargs)
    report["stages"]["organize_transfer"] = organize
    if not organize.get("ok"):
        blockers.append("movie_organize_transfer_failed")
        return _finalize_report(report, "blocked_organize_transfer", blockers, warnings)
    return _finalize_report(report, "organized_strm_pending_metadata", blockers, warnings, ok=True)


def render_mcu_movie_ingest_report(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    movie = report.get("movie") if isinstance(report.get("movie"), dict) else {}
    lines = [
        "# MCU Movie Ingest",
        "",
        f"- Movie: `{movie.get('title', '')} ({movie.get('year', '')})`",
        f"- TMDB: `{movie.get('tmdb_id', 0)}`",
        f"- Status: `{report.get('status', '')}`",
        f"- OK: `{bool(report.get('ok'))}`",
        f"- Dry run: `{bool(report.get('dry_run'))}`",
    ]
    blockers = report.get("blockers")
    if isinstance(blockers, list) and blockers:
        lines.extend(["", "## Blockers", ""])
        lines.extend(f"- `{blocker}`" for blocker in blockers)
    return "\n".join(lines)


def _selected_preview_item(preview: Dict[str, object], browse_index: int) -> Dict[str, object]:
    browse = preview.get("browse") if isinstance(preview.get("browse"), dict) else {}
    items = [item for item in browse.get("items", []) if isinstance(item, dict)]
    for index, item in enumerate(items, start=1):
        item_index = _positive_int(item.get("index")) or index
        if item_index != browse_index:
            continue
        if str(item.get("kind") or "") != "file":
            return {}
        if str(item.get("media_kind") or "video") != "video":
            return {}
        return item
    return {}


def _preview_video_items(preview: Dict[str, object]) -> List[Dict[str, object]]:
    browse = preview.get("browse") if isinstance(preview.get("browse"), dict) else {}
    return [
        item
        for item in browse.get("items", [])
        if isinstance(item, dict)
        and str(item.get("kind") or "") == "file"
        and str(item.get("media_kind") or "video") == "video"
    ]


def _unique_nested_preview_folder(preview: Dict[str, object]) -> Dict[str, object]:
    browse = preview.get("browse") if isinstance(preview.get("browse"), dict) else {}
    items = [item for item in browse.get("items", []) if isinstance(item, dict)]
    if any(str(item.get("media_kind") or "") == "video" for item in items):
        return {}
    folders = [
        item
        for item in items
        if str(item.get("kind") or "") == "folder" and str(item.get("file_id") or "")
    ]
    return folders[0] if len(folders) == 1 else {}


def _cloud_video_items(report: Dict[str, object]) -> List[Dict[str, object]]:
    if not isinstance(report, dict):
        return []
    return [
        item
        for item in report.get("items", [])
        if isinstance(item, dict)
        and str(item.get("kind") or "") == "file"
        and str(item.get("media_kind") or "video") == "video"
    ]


def _movie_subtitle_blockers(report: Dict[str, object]) -> List[str]:
    if not isinstance(report, dict) or not report.get("ok"):
        return sorted(set(["embedded_chinese_subtitle_gate_failed"] + _string_list(report.get("blockers") if isinstance(report, dict) else [])))
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    blockers: List[str] = []
    if int(summary.get("cloud_video_file_count") or 0) != 1:
        blockers.append("subtitle_audit_video_count_mismatch")
    if int(summary.get("files_with_chinese_embedded_subtitle_count") or 0) != 1:
        blockers.append("embedded_chinese_subtitle_missing")
    if int(summary.get("missing_chinese_embedded_subtitle_count") or 0) != 0:
        blockers.append("embedded_chinese_subtitle_missing")
    if int(summary.get("probe_failed_count") or 0) != 0:
        blockers.append("embedded_subtitle_probe_failed")
    return sorted(set(blockers))


def _safe_action(action: Callable[..., Dict[str, object]], **kwargs: object) -> Dict[str, object]:
    try:
        report = action(**kwargs)
    except Exception as exc:  # pragma: no cover - provider boundary guard
        return {"ok": False, "error_type": type(exc).__name__, "error": str(exc)[:240]}
    return report if isinstance(report, dict) else {"ok": False, "error_type": "invalid_provider_response"}


def _movie_staging_path(root: str, movie: object) -> str:
    if movie is None:
        return ""
    normalized_root = str(root or "").strip().rstrip("/")
    if not normalized_root.startswith("/未整理/MCU"):
        return ""
    title = re_safe_segment(str(getattr(movie, "title", "")))
    return f"{normalized_root}/{int(getattr(movie, 'order', 0)):02d}-{title}-{int(getattr(movie, 'year', 0))}"


def re_safe_segment(value: str) -> str:
    return "".join("-" if character in "/\\\0" else character for character in str(value or "")).strip(" .-")


def _first_string(value: object) -> str:
    if isinstance(value, list):
        return next((str(item).strip() for item in value if str(item).strip()), "")
    return str(value or "").strip()


def _positive_int(value: object) -> int:
    try:
        integer = int(value)
    except (TypeError, ValueError):
        return 0
    return integer if integer > 0 else 0


def _string_list(value: object) -> List[str]:
    return [str(item) for item in value] if isinstance(value, list) else []


def _finalize_report(
    report: Dict[str, object],
    status: str,
    blockers: List[str],
    warnings: List[str],
    *,
    ok: bool = False,
) -> Dict[str, object]:
    report["status"] = status
    report["ok"] = bool(ok and not blockers)
    report["blockers"] = sorted(set(blockers))
    report["warnings"] = sorted(set(warnings))
    return report


def _movie_ingest_safety() -> str:
    return (
        "dry-run share preview by default; receive and organize require separate explicit approvals. Exactly one "
        "2160p Blu-ray/UHD MKV or MP4 feature is accepted, embedded Chinese subtitles are required, and any failed "
        "gate blocks later stages. No ISO, WEB source, MoviePilot scrape, Emby request, cloud delete, qBittorrent "
        "action, hlink deletion, or local filesystem deletion is performed"
    )
