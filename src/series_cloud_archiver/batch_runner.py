from __future__ import annotations

import csv
import inspect
import io
import json
import re
import shlex
import urllib.parse
from collections import Counter
from dataclasses import dataclass
from pathlib import PurePosixPath
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from .cleanup_verify import audit_strm_embedded_subtitles, audit_strm_nfo_language, verify_strm_paths
from .emby import delete_stale_emby_paths, notify_and_verify_emby_media_updated
from .hlink_cleanup import (
    cleanup_empty_hlink_root,
    execute_cloud_hlink_cleanup,
    execute_cloud_source_orphan_multiroot_cleanup,
    preview_cloud_hlink_cleanup,
    preview_cloud_source_orphan_multiroot_cleanup,
)
from .moviepilot import scrape_mp_strm_path
from .mv3 import cleanup_mv3_cloud_duplicate_videos
from .qb_orphan_cleanup import preview_qb_orphan_torrent_cleanup, verify_no_hash_local_absent_cleanup
from .reporting import human_size
from .transfer_plan import DEFAULT_CLOUD_ROOT, DEFAULT_STRM_ROOT


AUTO_TRANSFER = "auto_ready_for_transfer_preview"
AUTO_CLEANUP = "auto_ready_for_validation_cleanup"
MANUAL_REVIEW = "manual_review"
SKIPPED = "skipped"
MANUAL_EXCLUSION = "manual_exclusion"
PRESERVED_PREVIEW_REVIEW_DECISIONS = {
    "blocked_after_finalize_gates",
    "blocked_after_transfer_run",
    "done_already_cleaned_noop",
    "done_cleanup_executed",
    "done_cleanup_verified",
    "manual_review_missing_embedded_chinese_subtitles",
    "manual_review_preview_blocked",
    "manual_review_transfer_failed",
    "ready_for_cleanup_approval",
    "ready_for_finalize_gates",
    "ready_for_receive_plan",
    "ready_for_transfer_approval",
    "skipped_manual_exclusion",
}
FINALIZE_BLOCKING_REVIEW_DECISIONS = {
    "blocked_after_finalize_gates",
    "blocked_after_transfer_run",
    "done_already_cleaned_noop",
    "done_cleanup_executed",
    "done_cleanup_verified",
    "manual_review_missing_embedded_chinese_subtitles",
    "manual_review_preview_blocked",
    "manual_review_transfer_failed",
    "ready_for_cleanup_approval",
    "ready_for_receive_plan",
    "ready_for_transfer_approval",
    "skipped_manual_exclusion",
}
PRIOR_REVIEW_DECISION_RANK = {
    "done_cleanup_verified": 100,
    "done_cleanup_executed": 95,
    "done_already_cleaned_noop": 90,
    "skipped_manual_exclusion": 85,
    "ready_for_cleanup_approval": 80,
    "blocked_after_finalize_gates": 75,
    "ready_for_finalize_gates": 70,
    "manual_review_missing_embedded_chinese_subtitles": 68,
    "manual_review_transfer_failed": 65,
    "blocked_after_transfer_run": 60,
    "ready_for_transfer_approval": 55,
    "ready_for_receive_plan": 50,
    "manual_review_preview_blocked": 45,
    "manual_review_required": 20,
    "ready_for_share_preview": 10,
}


@dataclass
class BatchFinalizeActions:
    verify_strm: Callable[..., Dict[str, object]] = verify_strm_paths
    cloud_duplicate_cleanup: Callable[..., Dict[str, object]] = cleanup_mv3_cloud_duplicate_videos
    audit_embedded_subtitles: Callable[..., Dict[str, object]] = audit_strm_embedded_subtitles
    scrape_mp_strm: Callable[..., Dict[str, object]] = scrape_mp_strm_path
    audit_nfo_language: Callable[..., Dict[str, object]] = audit_strm_nfo_language
    emby_media_updated: Callable[..., Dict[str, object]] = notify_and_verify_emby_media_updated
    emby_delete_stale: Callable[..., Dict[str, object]] = delete_stale_emby_paths
    cleanup_preview: Callable[..., Dict[str, object]] = preview_cloud_hlink_cleanup
    cleanup_execute: Callable[..., Dict[str, object]] = execute_cloud_hlink_cleanup
    empty_hlink_root_cleanup: Callable[..., Dict[str, object]] = cleanup_empty_hlink_root
    source_orphan_multiroot_preview: Callable[..., Dict[str, object]] = preview_cloud_source_orphan_multiroot_cleanup
    source_orphan_multiroot_execute: Callable[..., Dict[str, object]] = execute_cloud_source_orphan_multiroot_cleanup
    qb_orphan_preview: Callable[..., Dict[str, object]] = preview_qb_orphan_torrent_cleanup
    no_hash_local_absent_verify: Callable[..., Dict[str, object]] = verify_no_hash_local_absent_cleanup


def build_batch_plan(
    *,
    cloud_report: Dict[str, object],
    transfer_plan: Optional[Dict[str, object]] = None,
    share_search_plan: Optional[Dict[str, object]] = None,
    share_search_plans: Optional[Sequence[Dict[str, object]]] = None,
    cleanup_preview_reports: Optional[Sequence[Dict[str, object]]] = None,
    scan_report: Optional[Dict[str, object]] = None,
    cloud_root: str = DEFAULT_CLOUD_ROOT,
    mv3_strm_root: str = DEFAULT_STRM_ROOT,
    host_strm_root: str = "",
    emby_strm_root: str = "",
    env_file: str = "",
    min_candidate_score: int = 60,
    max_auto_size_delta: float = 0.35,
    required_target_prefix: str = "/已整理",
    forbidden_target_prefixes: Optional[Sequence[str]] = None,
    manual_exclusions: Optional[Sequence[Dict[str, object]]] = None,
    limit: int = 0,
) -> Dict[str, object]:
    """Build a readonly batch state-machine plan from existing scan/search reports."""

    effective_share_search_plan = merge_share_search_plans(
        ([share_search_plan] if share_search_plan else []) + list(share_search_plans or [])
    )
    cloud_items = [item for item in cloud_report.get("items", []) if isinstance(item, dict)]
    transfer_by_key = _items_by_identity((transfer_plan or {}).get("items", []))
    share_by_key = _items_by_identity((effective_share_search_plan or {}).get("items", []))
    cleanup_by_key = _cleanup_previews_by_identity(cleanup_preview_reports or [])
    scan_by_key = _scan_candidates_by_identity((scan_report or {}).get("candidates", []))
    forbidden = [str(item) for item in (forbidden_target_prefixes or []) if str(item)]
    exclusions = normalize_manual_exclusions(manual_exclusions or [])

    rows: List[Dict[str, object]] = []
    for item in cloud_items:
        key = _identity_key(item)
        transfer_item = transfer_by_key.get(key, {})
        share_item = share_by_key.get(key, {})
        cleanup_preview = cleanup_by_key.get(key, {})
        scan_candidates = scan_by_key.get(key, [])
        row = _batch_item(
            item,
            transfer_item,
            share_item,
            cleanup_preview,
            scan_candidates,
            env_file=env_file,
            cloud_root=cloud_root,
            mv3_strm_root=mv3_strm_root,
            host_strm_root=host_strm_root,
            emby_strm_root=emby_strm_root,
            min_candidate_score=min_candidate_score,
            max_auto_size_delta=max_auto_size_delta,
            required_target_prefix=required_target_prefix,
            forbidden_target_prefixes=forbidden,
        )
        exclusion = match_manual_exclusion(row, exclusions)
        if exclusion:
            row = _batch_item_with_manual_exclusion(row, exclusion)
        rows.append(row)

    rows.sort(key=_batch_sort_key)
    total_rows = len(rows)
    if limit > 0:
        rows = rows[:limit]

    counts = Counter(str(row.get("bucket") or "") for row in rows)
    return {
        "mode": "readonly-batch-state-plan",
        "source_modes": {
            "scan": (scan_report or {}).get("mode", ""),
            "cloud": cloud_report.get("mode", ""),
            "transfer": (transfer_plan or {}).get("mode", ""),
            "share_search": (effective_share_search_plan or {}).get("mode", ""),
        },
        "total_items_before_limit": total_rows,
        "planned_items": len(rows),
        "bucket_counts": dict(sorted(counts.items())),
        "settings": {
            "cloud_root": cloud_root,
            "mv3_strm_root": mv3_strm_root,
            "host_strm_root": host_strm_root,
            "emby_strm_root": emby_strm_root,
            "min_candidate_score": min_candidate_score,
            "max_auto_size_delta": max_auto_size_delta,
            "required_target_prefix": required_target_prefix,
            "forbidden_target_prefixes": forbidden,
            "share_search_plan_count": int((effective_share_search_plan or {}).get("input_plan_count") or 0),
            "cleanup_preview_report_count": len(cleanup_preview_reports or []),
            "manual_exclusion_count": len(exclusions),
        },
        "items": rows,
        "auto_transfer_items": [row for row in rows if row.get("bucket") == AUTO_TRANSFER],
        "auto_validation_cleanup_items": [row for row in rows if row.get("bucket") == AUTO_CLEANUP],
        "manual_review_items": [row for row in rows if row.get("bucket") == MANUAL_REVIEW],
        "skipped_items": [row for row in rows if row.get("bucket") == SKIPPED],
        "warnings": _batch_warnings(cloud_report, transfer_plan, effective_share_search_plan),
        "safety": (
            "readonly batch state plan only; no MV3 receive, organize transfer, STRM generation, "
            "MoviePilot scrape, Emby refresh, qBittorrent action, hlink deletion, source deletion, "
            "cloud media write, or filesystem deletion is performed"
        ),
    }


def merge_share_search_plans(plans: Sequence[Dict[str, object]]) -> Optional[Dict[str, object]]:
    valid_plans = [plan for plan in plans if isinstance(plan, dict)]
    if not valid_plans:
        return None

    chosen_by_key: Dict[Tuple[int, int], Dict[str, object]] = {}
    duplicate_counts: Counter = Counter()
    warnings: List[str] = []
    source_modes: List[str] = []
    available_items = 0

    for plan_index, plan in enumerate(valid_plans, start=1):
        mode = str(plan.get("mode") or "")
        if mode:
            source_modes.append(mode)
        available_items = max(available_items, int(plan.get("available_items") or 0))
        raw_warnings = plan.get("warnings")
        if isinstance(raw_warnings, list):
            warnings.extend(str(item) for item in raw_warnings if str(item))

        for item in plan.get("items", []):
            if not isinstance(item, dict):
                continue
            key = _identity_key(item)
            if key == (0, 0):
                continue
            duplicate_counts[key] += 1
            enriched = dict(item)
            enriched["merged_from_plan_index"] = plan_index
            existing = chosen_by_key.get(key)
            if existing is None or _share_plan_item_rank(enriched) > _share_plan_item_rank(existing):
                chosen_by_key[key] = enriched

    items = [dict(item) for item in chosen_by_key.values()]
    for item in items:
        key = _identity_key(item)
        item["merged_duplicate_count"] = int(duplicate_counts.get(key, 0))
    items.sort(key=lambda item: (int(item.get("priority") or 999999), int(item.get("tmdbid") or 0), int(item.get("season") or 0)))
    return {
        "mode": "readonly-mv3-share-search-plan-merged",
        "source_modes": sorted(set(source_modes)),
        "input_plan_count": len(valid_plans),
        "available_items": available_items,
        "planned_items": len(items),
        "ready_items": sum(1 for item in items if isinstance(item.get("recommended_candidate"), dict) and item.get("recommended_candidate")),
        "items": items,
        "warnings": sorted(set(warnings)),
        "safety": (
            "merged readonly MV3 resource-search plans only; no share receive, organize transfer, STRM generation, "
            "qBittorrent action, hlink deletion, or filesystem deletion is performed"
        ),
    }


def render_batch_plan(plan: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(plan, ensure_ascii=False, indent=2)
    if output_format == "csv":
        return _render_csv(plan)
    return _render_markdown(plan)


def build_batch_review_report(
    batch_plan: Dict[str, object],
    *,
    share_preview_reports: Optional[Sequence[Dict[str, object]]] = None,
    transfer_run_reports: Optional[Sequence[Dict[str, object]]] = None,
    finalize_run_reports: Optional[Sequence[Dict[str, object]]] = None,
    post_cleanup_reports: Optional[Sequence[Dict[str, object]]] = None,
    prior_review_reports: Optional[Sequence[Dict[str, object]]] = None,
) -> Dict[str, object]:
    """Build a readonly human-review report from batch state and run reports."""

    preview_by_key = _review_preview_by_identity(share_preview_reports or [])
    transfer_by_key = _review_transfer_by_identity(transfer_run_reports or [])
    finalize_by_key = _review_finalize_by_identity(finalize_run_reports or [])
    finalize_gate_reports = _post_cleanup_reports_from_finalize_runs(finalize_run_reports or [])
    post_cleanup_by_key = _review_post_cleanup_by_identity([*finalize_gate_reports, *(post_cleanup_reports or [])])
    prior_review_by_key = _review_report_by_identity_reports(prior_review_reports or [])
    rows: List[Dict[str, object]] = []

    for index, item in enumerate(batch_plan.get("items", []), start=1):
        if not isinstance(item, dict):
            continue
        key = _review_identity_key(item)
        row = _batch_review_row(
            index,
            item,
            preview_by_key.get(key, {}),
            transfer_by_key.get(key, {}),
            finalize_by_key.get(key, {}),
            post_cleanup_by_key.get(key, {}),
        )
        row = _review_row_with_prior_decision(row, prior_review_by_key.get(key, {}))
        rows.append(row)

    decision_counts = Counter(str(row.get("decision") or "") for row in rows)
    bucket_counts = Counter(str(row.get("bucket") or "") for row in rows)
    return {
        "mode": "readonly-batch-human-review-report",
        "source_mode": batch_plan.get("mode", ""),
        "total_items": len(rows),
        "decision_counts": dict(sorted(decision_counts.items())),
        "bucket_counts": dict(sorted(bucket_counts.items())),
        "input_report_counts": {
            "share_preview": len(share_preview_reports or []),
            "transfer_run": len(transfer_run_reports or []),
            "finalize_run": len(finalize_run_reports or []),
            "post_cleanup": len(post_cleanup_reports or []),
            "prior_review": len(prior_review_reports or []),
        },
        "items": rows,
        "safety": (
            "readonly human-review report only; no scan, MV3 receive, organize transfer, STRM generation, "
            "MoviePilot scrape, Emby refresh, qBittorrent action, hlink deletion, source deletion, "
            "cloud media write, or filesystem deletion is performed"
        ),
    }


def render_batch_review_report(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    if output_format == "csv":
        return _render_review_csv(report)
    return _render_review_markdown(report)


def filter_batch_plan_by_review(
    batch_plan: Dict[str, object],
    review_report: Dict[str, object],
    *,
    decisions: Optional[Sequence[str]] = None,
    manual_exclusions: Optional[Sequence[Dict[str, object]]] = None,
    limit: int = 0,
) -> Dict[str, object]:
    """Build a readonly subset batch plan from review decisions."""

    wanted = {str(decision) for decision in (decisions or ["ready_for_finalize_gates"]) if str(decision)}
    review_by_key = _review_report_by_identity(review_report)
    source_items = [item for item in batch_plan.get("items", []) if isinstance(item, dict)]
    exclusions = normalize_manual_exclusions(manual_exclusions or [])
    rows: List[Dict[str, object]] = []
    skipped: List[Dict[str, object]] = []

    for item in source_items:
        key = _review_identity_key(item)
        review_item = review_by_key.get(key, {})
        decision = _review_filter_decision(review_item)
        enriched = dict(item)
        enriched["review_decision"] = decision
        if review_item.get("next_action"):
            enriched["review_next_action"] = review_item.get("next_action")
        if review_item.get("reason_summary"):
            enriched["review_reason_summary"] = review_item.get("reason_summary")
        if review_item.get("coverage") and review_item.get("coverage") != decision:
            enriched["review_coverage"] = review_item.get("coverage")
        exclusion = match_manual_exclusion(enriched, exclusions)
        if exclusion:
            skipped_row = _batch_item_with_manual_exclusion(enriched, exclusion)
            skipped_row["filter_skip_reason"] = "manual_exclusion"
            skipped.append(skipped_row)
            continue
        if decision in wanted:
            rows.append(enriched)
        else:
            skipped_row = dict(enriched)
            skipped_row["filter_skip_reason"] = "decision_not_selected" if decision else "review_decision_missing"
            skipped.append(skipped_row)

    total_selected = len(rows)
    if limit > 0:
        skipped.extend(
            dict(item, filter_skip_reason="limit_exceeded")
            for item in rows[limit:]
        )
        rows = rows[:limit]

    counts = Counter(str(row.get("bucket") or "") for row in rows)
    decision_counts = Counter(str(row.get("review_decision") or "") for row in rows)
    source_counts = Counter(str(item.get("bucket") or "") for item in source_items)
    return {
        "mode": "readonly-batch-state-plan",
        "source_mode": "readonly-batch-plan-filter",
        "source_batch_mode": batch_plan.get("mode", ""),
        "source_review_mode": review_report.get("mode", ""),
        "source_total_items": len(source_items),
        "total_items_before_limit": total_selected,
        "planned_items": len(rows),
        "bucket_counts": dict(sorted(counts.items())),
        "selected_decision_counts": dict(sorted(decision_counts.items())),
        "source_bucket_counts": dict(sorted(source_counts.items())),
        "settings": dict(batch_plan.get("settings") if isinstance(batch_plan.get("settings"), dict) else {}),
        "source_modes": dict(batch_plan.get("source_modes") if isinstance(batch_plan.get("source_modes"), dict) else {}),
        "filter": {
            "decisions": sorted(wanted),
            "limit": limit,
            "skipped_items": len(skipped),
            "manual_exclusion_count": len(exclusions),
        },
        "items": rows,
        "auto_transfer_items": [row for row in rows if row.get("bucket") == AUTO_TRANSFER],
        "auto_validation_cleanup_items": [row for row in rows if row.get("bucket") == AUTO_CLEANUP],
        "manual_review_items": [row for row in rows if row.get("bucket") == MANUAL_REVIEW],
        "skipped_items": [row for row in rows if row.get("bucket") == SKIPPED],
        "filter_skipped_items": skipped,
        "warnings": _string_list(batch_plan.get("warnings")),
        "safety": (
            "readonly batch plan filter only; no scan, MV3 receive, organize transfer, STRM generation, "
            "MoviePilot scrape, Emby refresh, qBittorrent action, hlink deletion, source deletion, "
            "cloud media write, or filesystem deletion is performed"
        ),
    }


def _review_filter_decision(review_item: Dict[str, object]) -> str:
    for field in ("decision", "coverage", "review_decision"):
        value = review_item.get(field)
        if value:
            return str(value)
    return ""


def build_batch_finalize_plan(
    batch_plan: Dict[str, object],
    *,
    env_file: str = "",
    cloud_root: str = "",
    host_strm_root: str = "",
    mp_strm_root: str = "",
    service_strm_root: str = "",
    required_target_prefix: str = "",
    forbidden_target_prefixes: Optional[Sequence[str]] = None,
    manual_exclusions: Optional[Sequence[Dict[str, object]]] = None,
    review_reports: Optional[Sequence[Dict[str, object]]] = None,
    offset: int = 0,
    limit: int = 0,
    embedded_subtitle_policy: str = "auto",
) -> Dict[str, object]:
    """Build a dry-run state-machine plan for STRM scrape, Emby verify, and cleanup gates."""

    settings = batch_plan.get("settings") if isinstance(batch_plan.get("settings"), dict) else {}
    effective_cloud_root = cloud_root or str(settings.get("cloud_root") or DEFAULT_CLOUD_ROOT)
    effective_host_strm_root = host_strm_root or str(settings.get("host_strm_root") or "")
    effective_service_strm_root = service_strm_root or str(settings.get("emby_strm_root") or "")
    effective_embedded_subtitle_policy = _normalize_embedded_subtitle_policy(
        embedded_subtitle_policy or str(settings.get("embedded_subtitle_policy") or "auto")
    )
    forbidden = [str(item) for item in (forbidden_target_prefixes or settings.get("forbidden_target_prefixes") or []) if str(item)]
    exclusions = normalize_manual_exclusions(manual_exclusions or settings.get("manual_exclusions") or [])
    review_by_key = _review_report_by_identity_reports(review_reports or [])
    rows: List[Dict[str, object]] = []

    ready_seen = 0
    windowed_ready_only = offset > 0 or limit > 0
    for index, item in enumerate(batch_plan.get("items", []), start=1):
        if not isinstance(item, dict):
            continue
        row = _finalize_plan_row(
            index,
            item,
            env_file=env_file,
            cloud_root=effective_cloud_root,
            host_strm_root=effective_host_strm_root,
            mp_strm_root=mp_strm_root,
            service_strm_root=effective_service_strm_root,
            required_target_prefix=required_target_prefix,
            forbidden_target_prefixes=forbidden,
            embedded_subtitle_policy=effective_embedded_subtitle_policy,
        )
        exclusion = match_manual_exclusion(row, exclusions)
        if exclusion:
            row = _finalize_plan_row_with_manual_exclusion(row, exclusion)
        else:
            review_item = review_by_key.get(_finalize_identity_key(row), {})
            row = _finalize_plan_row_with_prior_review(row, review_item)
        if row.get("status") == "planned_finalize":
            if ready_seen < max(0, offset):
                ready_seen += 1
                continue
            ready_seen += 1
        elif windowed_ready_only:
            continue
        rows.append(row)
        if limit > 0 and sum(1 for candidate in rows if candidate.get("status") == "planned_finalize") >= limit:
            break

    return {
        "mode": "readonly-batch-finalize-plan",
        "source_mode": batch_plan.get("mode", ""),
        "planned_items": len(rows),
        "finalize_ready_items": sum(1 for row in rows if row.get("status") == "planned_finalize"),
        "skipped_items": sum(1 for row in rows if str(row.get("status") or "").startswith("skipped")),
        "settings": {
            "env_file": env_file,
            "cloud_root": effective_cloud_root,
            "host_strm_root": effective_host_strm_root,
            "mp_strm_root": mp_strm_root,
            "service_strm_root": effective_service_strm_root,
            "required_target_prefix": required_target_prefix,
            "forbidden_target_prefixes": forbidden,
            "manual_exclusion_count": len(exclusions),
            "review_report_count": len(review_reports or []),
            "offset": offset,
            "limit": limit,
            "embedded_subtitle_policy": effective_embedded_subtitle_policy,
        },
        "items": rows,
        "safety": (
            "readonly batch finalize plan only; generated commands are ordered gates for STRM verification, "
            "MoviePilot STRM-side scrape, NFO audit, Emby local update, cleanup preview, and approval-gated cleanup. "
            "No command is executed by this plan, and destructive cleanup commands intentionally omit approval flags."
        ),
    }


def render_batch_finalize_plan(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    lines = [
        "# Batch Finalize Plan",
        "",
        f"- Mode: `{report.get('mode', '')}`",
        f"- Planned rows: `{report.get('planned_items', 0)}`",
        f"- Ready: `{report.get('finalize_ready_items', 0)}`",
        f"- Skipped: `{report.get('skipped_items', 0)}`",
        "- Safety: readonly plan only; approval flags are absent from cleanup commands.",
        "",
        "| Status | TMDB | S | Episodes | Title | Hlink | Reason |",
        "| --- | ---: | ---: | ---: | --- | --- | --- |",
    ]
    for item in report.get("items", []):
        if not isinstance(item, dict):
            continue
        reason = ", ".join(_string_list(item.get("skip_reasons")) + _string_list(item.get("blockers")))
        lines.append(
            "| {status} | {tmdbid} | {season} | {episodes} | {title} | {hlink} | {reason} |".format(
                status=item.get("status", ""),
                tmdbid=item.get("tmdbid") or "",
                season=item.get("season") or "",
                episodes=item.get("expected_episode_count") or "",
                title=_escape_cell(str(item.get("title") or "")),
                hlink=_escape_cell(str(item.get("hlink_root") or "")),
                reason=_escape_cell(reason),
            )
        )
    return "\n".join(lines)


def apply_finalize_expected_updates(
    finalize_plan: Dict[str, object],
    expected_update_plan: Dict[str, object],
    *,
    limit_to_updates: bool = True,
    host_strm_root: str = "",
    mp_strm_root: str = "",
    service_strm_root: str = "",
) -> Dict[str, object]:
    """Return a new finalize plan with reviewed expected episode updates applied.

    The input plans are not modified. Only rows whose expected-update status is
    ready_for_expected_update are changed; the caller must rerun finalize gates.
    """

    updates = _ready_expected_updates(expected_update_plan)
    source_settings = finalize_plan.get("settings") if isinstance(finalize_plan.get("settings"), dict) else {}
    effective_host_strm_root = host_strm_root or str(source_settings.get("host_strm_root") or "")
    rows: List[Dict[str, object]] = []
    applied = 0
    skipped = 0
    for item in finalize_plan.get("items", []):
        if not isinstance(item, dict):
            continue
        key = _finalize_identity_key(item)
        update = updates.get(key)
        if not update:
            if not limit_to_updates:
                rows.append(dict(item))
            continue
        if item.get("status") != "planned_finalize":
            skipped += 1
            if not limit_to_updates:
                rows.append(dict(item))
            continue
        rows.append(
            _finalize_item_with_expected_update(
                item,
                update,
                host_strm_root=effective_host_strm_root,
                mp_strm_root=mp_strm_root,
                service_strm_root=service_strm_root,
            )
        )
        applied += 1

    status_counts = Counter(str(row.get("status") or "") for row in rows)
    settings = dict(finalize_plan.get("settings") if isinstance(finalize_plan.get("settings"), dict) else {})
    settings.update(
        {
            "expected_update_source_mode": str(expected_update_plan.get("mode") or ""),
            "limit_to_updates": limit_to_updates,
            "applied_expected_update_items": applied,
            "skipped_expected_update_items": skipped,
            "expected_update_host_strm_root": effective_host_strm_root,
            "expected_update_mp_strm_root": mp_strm_root,
            "expected_update_service_strm_root": service_strm_root,
        }
    )
    return {
        "mode": "readonly-batch-finalize-plan",
        "source_mode": str(finalize_plan.get("mode") or ""),
        "planned_items": len(rows),
        "finalize_ready_items": sum(1 for row in rows if row.get("status") == "planned_finalize"),
        "skipped_items": sum(1 for row in rows if str(row.get("status") or "").startswith("skipped")),
        "status_counts": dict(sorted(status_counts.items())),
        "settings": settings,
        "items": rows,
        "safety": (
            "readonly finalize plan with expected episode updates applied. No command is executed, no service is called, "
            "and destructive cleanup commands still require explicit approval after rerun gates pass."
        ),
    }


def run_batch_finalize(
    finalize_plan: Dict[str, object],
    *,
    output_dir: str,
    config: object,
    offset: int = 0,
    limit: int = 0,
    title_filters: Optional[Sequence[str]] = None,
    manual_exclusions: Optional[Sequence[Dict[str, object]]] = None,
    continue_on_error: bool = False,
    execute_scrape: bool = False,
    approve_cloud_duplicate_delete: bool = False,
    approve_emby_stale_delete: bool = False,
    approve_delete: bool = False,
    approve_source_orphan_delete: bool = False,
    min_seed_days: int = 7,
    cloud_media_storage: str = "115-default",
    timeout: int = 20,
    scrape_timeout: int = 120,
    nfo_min_chinese_ratio: float = 0.35,
    nfo_sample_limit: int = 50,
    embedded_subtitle_probe_binary: str = "",
    embedded_subtitle_probe_timeout: int = 45,
    embedded_subtitle_policy: str = "auto",
    actions: Optional[BatchFinalizeActions] = None,
) -> Dict[str, object]:
    """Execute post-transfer gates from a finalize plan.

    The runner is deliberately gate-first: each item stops at the first failed
    stage, and destructive cleanup requires approve_delete=True.
    """

    actions = actions or BatchFinalizeActions()
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    filters = [value for value in (title_filters or []) if str(value)]
    exclusions = normalize_manual_exclusions(manual_exclusions or [])
    candidates, candidate_exclusions = _finalize_run_candidates(finalize_plan, filters, exclusions)
    if offset > 0:
        candidates = candidates[offset:]
    if limit > 0:
        candidates = candidates[:limit]

    rows: List[Dict[str, object]] = list(candidate_exclusions)
    halted = False
    for item in candidates:
        try:
            row = _run_finalize_item(
                item,
                output_dir=output_path,
                config=config,
                execute_scrape=execute_scrape,
                approve_cloud_duplicate_delete=approve_cloud_duplicate_delete,
                approve_emby_stale_delete=approve_emby_stale_delete,
                approve_delete=approve_delete,
                approve_source_orphan_delete=approve_source_orphan_delete,
                min_seed_days=min_seed_days,
                cloud_media_storage=cloud_media_storage,
                timeout=timeout,
                scrape_timeout=scrape_timeout,
                nfo_min_chinese_ratio=nfo_min_chinese_ratio,
                nfo_sample_limit=nfo_sample_limit,
                embedded_subtitle_probe_binary=embedded_subtitle_probe_binary,
                embedded_subtitle_probe_timeout=embedded_subtitle_probe_timeout,
                embedded_subtitle_policy=embedded_subtitle_policy,
                actions=actions,
            )
        except Exception as exc:  # pragma: no cover - exact exception classes depend on external services
            row = _finalize_exception_row(item, output_path, exc)
        rows.append(row)
        if row.get("status") not in {"cleanup_executed", "cleanup_waiting_for_approval", "source_orphan_cleanup_waiting_for_approval", "already_cleaned_noop"} and not continue_on_error:
            halted = True
            break

    status_counts = Counter(str(row.get("status") or "") for row in rows)
    stage_counts = Counter(
        str(stage.get("stage") or "")
        for row in rows
        for stage in row.get("stages", [])
        if isinstance(stage, dict)
    )
    return {
        "mode": "batch-finalize-run",
        "source_mode": finalize_plan.get("mode", ""),
        "ok": all(row.get("status") in {"cleanup_executed", "cleanup_waiting_for_approval", "source_orphan_cleanup_waiting_for_approval", "already_cleaned_noop", "skipped_manual_exclusion"} for row in rows) and not halted,
        "halted": halted,
        "planned_items": len(candidates) + len(candidate_exclusions),
        "processed_items": len(rows),
        "status_counts": dict(sorted(status_counts.items())),
        "stage_counts": dict(sorted(stage_counts.items())),
        "settings": {
            "output_dir": str(output_path),
            "offset": offset,
            "limit": limit,
            "title_filters": filters,
            "manual_exclusion_count": len(exclusions),
            "continue_on_error": continue_on_error,
            "execute_scrape": execute_scrape,
            "approve_cloud_duplicate_delete": approve_cloud_duplicate_delete,
            "approve_emby_stale_delete": approve_emby_stale_delete,
            "approve_delete": approve_delete,
            "approve_source_orphan_delete": approve_source_orphan_delete,
            "min_seed_days": min_seed_days,
            "cloud_media_storage": cloud_media_storage,
            "timeout": timeout,
            "scrape_timeout": scrape_timeout,
            "nfo_min_chinese_ratio": nfo_min_chinese_ratio,
            "nfo_sample_limit": nfo_sample_limit,
            "embedded_subtitle_probe_binary": embedded_subtitle_probe_binary,
            "embedded_subtitle_probe_timeout": embedded_subtitle_probe_timeout,
            "embedded_subtitle_policy": _normalize_embedded_subtitle_policy(embedded_subtitle_policy),
        },
        "items": rows,
        "safety": (
            "batch finalize runner executes ordered gates only. MoviePilot scraping requires execute_scrape=true; "
            "qB/hlink cleanup requires approve_delete=true and a fresh ready cloud-hlink cleanup preview; "
            "source-only recovery after partial cleanup requires approve_source_orphan_delete=true."
        ),
    }


def run_batch_source_orphan_recovery(
    finalize_run_report: Dict[str, object],
    *,
    output_dir: str,
    config: object,
    title_filters: Optional[Sequence[str]] = None,
    limit: int = 0,
    approve_delete: bool = False,
    cloud_media_storage: str = "115-default",
    actions: Optional[BatchFinalizeActions] = None,
) -> Dict[str, object]:
    actions = actions or BatchFinalizeActions()
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    filters = [str(value) for value in (title_filters or []) if str(value)]
    candidates = [
        item
        for item in (finalize_run_report.get("items") if isinstance(finalize_run_report.get("items"), list) else [])
        if isinstance(item, dict) and _source_orphan_recovery_candidate(item, filters)
    ]
    if limit > 0:
        candidates = candidates[:limit]

    rows: List[Dict[str, object]] = []
    for item in candidates:
        rows.append(
            _run_source_orphan_recovery_item(
                item,
                output_dir=output_path,
                config=config,
                approve_delete=approve_delete,
                cloud_media_storage=cloud_media_storage,
                actions=actions,
            )
        )

    status_counts = Counter(str(row.get("status") or "") for row in rows)
    stage_counts = Counter(
        str(stage.get("stage") or "")
        for row in rows
        for stage in row.get("stages", [])
        if isinstance(stage, dict)
    )
    return {
        "mode": "batch-source-orphan-recovery-run",
        "source_mode": finalize_run_report.get("mode", ""),
        "ok": all(row.get("status") in {"source_orphan_cleanup_waiting_for_approval", "cleanup_executed", "already_cleaned_noop"} for row in rows),
        "planned_items": len(candidates),
        "processed_items": len(rows),
        "status_counts": dict(sorted(status_counts.items())),
        "stage_counts": dict(sorted(stage_counts.items())),
        "settings": {
            "output_dir": str(output_path),
            "title_filters": filters,
            "limit": limit,
            "approve_delete": approve_delete,
            "cloud_media_storage": cloud_media_storage,
        },
        "items": rows,
        "safety": (
            "batch source-orphan recovery only processes prior failed cloud-hlink cleanup executions where qB delete "
            "and hlink delete already succeeded and the only remaining blocker is explicit source roots with videos. "
            "Source deletion requires approve_delete=true after fresh source-orphan preview passes."
        ),
    }


def render_batch_source_orphan_recovery(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    lines = [
        "# Batch Source Orphan Recovery",
        "",
        f"- Mode: `{report.get('mode', '')}`",
        f"- OK: `{bool(report.get('ok'))}`",
        f"- Processed: `{report.get('processed_items', 0)}` / `{report.get('planned_items', 0)}`",
        f"- Status counts: `{report.get('status_counts', {})}`",
        "- Safety: source deletion runs only with explicit approval after fresh source-orphan preview.",
        "",
        "| Status | TMDB | S | Episodes | Title | Last stage | Blockers |",
        "| --- | ---: | ---: | ---: | --- | --- | --- |",
    ]
    for item in report.get("items", []):
        if not isinstance(item, dict):
            continue
        stages = item.get("stages") if isinstance(item.get("stages"), list) else []
        last_stage = str(stages[-1].get("stage") or "") if stages and isinstance(stages[-1], dict) else ""
        lines.append(
            "| {status} | {tmdbid} | {season} | {episodes} | {title} | {stage} | {blockers} |".format(
                status=item.get("status", ""),
                tmdbid=item.get("tmdbid") or "",
                season=item.get("season") or "",
                episodes=item.get("expected_episode_count") or "",
                title=_escape_cell(str(item.get("title") or "")),
                stage=_escape_cell(last_stage),
                blockers=_escape_cell(", ".join(_string_list(item.get("blockers")))),
            )
        )
    return "\n".join(lines)


def render_batch_finalize_run(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    lines = [
        "# Batch Finalize Run",
        "",
        f"- Mode: `{report.get('mode', '')}`",
        f"- OK: `{bool(report.get('ok'))}`",
        f"- Halted: `{bool(report.get('halted'))}`",
        f"- Processed: `{report.get('processed_items', 0)}` / `{report.get('planned_items', 0)}`",
        f"- Status counts: `{report.get('status_counts', {})}`",
        "- Safety: cleanup runs only with explicit approval after all gates pass.",
        "",
        "| Status | TMDB | S | Episodes | Title | Last stage | Blockers |",
        "| --- | ---: | ---: | ---: | --- | --- | --- |",
    ]
    for item in report.get("items", []):
        if not isinstance(item, dict):
            continue
        stages = item.get("stages") if isinstance(item.get("stages"), list) else []
        last_stage = ""
        if stages and isinstance(stages[-1], dict):
            last_stage = str(stages[-1].get("stage") or "")
        lines.append(
            "| {status} | {tmdbid} | {season} | {episodes} | {title} | {stage} | {blockers} |".format(
                status=item.get("status", ""),
                tmdbid=item.get("tmdbid") or "",
                season=item.get("season") or "",
                episodes=item.get("expected_episode_count") or "",
                title=_escape_cell(str(item.get("title") or "")),
                stage=_escape_cell(last_stage),
                blockers=_escape_cell(", ".join(_string_list(item.get("blockers")))),
            )
        )
    return "\n".join(lines)


def _source_orphan_recovery_candidate(item: Dict[str, object], filters: Sequence[str]) -> bool:
    if str(item.get("status") or "") not in {"failed_cleanup_execute", "source_orphan_cleanup_waiting_for_approval"}:
        return False
    title = str(item.get("title") or "")
    if filters and not any(value.lower() in title.lower() for value in filters):
        return False
    report = _stage_report(item, "cloud_hlink_cleanup_execute")
    return _cleanup_execute_left_only_source_videos(report)


def _run_source_orphan_recovery_item(
    item: Dict[str, object],
    *,
    output_dir: Path,
    config: object,
    approve_delete: bool,
    cloud_media_storage: str,
    actions: BatchFinalizeActions,
) -> Dict[str, object]:
    title = str(item.get("title") or "")
    tmdbid = int(item.get("tmdbid") or 0)
    season = int(item.get("season") or 0)
    expected_count = int(item.get("expected_episode_count") or 0)
    source_paths = _string_list(item.get("source_paths"))
    hlink_root = str(item.get("hlink_root") or "").rstrip("/")
    strm_root = str(item.get("strm_root") or "").rstrip("/")
    required_prefix = str(item.get("required_target_prefix") or item.get("strm_target_prefix") or "").rstrip("/")
    if not required_prefix:
        required_prefix = _detect_single_strm_target_prefix(strm_root) or _cloud_target_prefix_from_strm_root(strm_root)
    forbidden_prefixes = _string_list(item.get("forbidden_target_prefixes"))
    cloud_title_path = str(item.get("cloud_title_path") or _cloud_title_path_from_cloud_path(required_prefix) or _cloud_title_path_from_strm_root(strm_root)).rstrip("/")
    execute_report = _stage_report(item, "cloud_hlink_cleanup_execute")
    report_prefix = str((item.get("command_context") or {}).get("report_prefix") if isinstance(item.get("command_context"), dict) else "") or _report_prefix(title, tmdbid, season)
    expected_min, expected_max = _expected_range_from_execute_report(execute_report, expected_count)

    row: Dict[str, object] = {
        "status": "running",
        "title": title,
        "tmdbid": tmdbid,
        "season": season,
        "expected_episode_count": expected_count,
        "source_paths": source_paths,
        "hlink_root": hlink_root,
        "strm_root": strm_root,
        "cloud_title_path": cloud_title_path,
        "required_target_prefix": required_prefix,
        "stages": [],
        "blockers": [],
        "warnings": [],
    }
    if not _cleanup_execute_left_only_source_videos(execute_report):
        row["status"] = "not_recoverable"
        row["blockers"] = ["source_orphan_recovery_candidate_required"]
        return row

    preview = _source_orphan_recovery_preview(
        execute_report,
        actions=actions,
        config=config,
        title=title,
        tmdbid=tmdbid,
        source_paths=source_paths,
        hlink_root=hlink_root,
        strm_root=strm_root,
        expected_count=expected_count,
        expected_min=expected_min,
        expected_max=expected_max,
        required_prefix=required_prefix,
        forbidden_prefixes=forbidden_prefixes,
        cloud_title_path=cloud_title_path,
        cloud_media_storage=cloud_media_storage,
    )
    if not preview:
        row["status"] = "failed_source_orphan_cleanup_preview"
        row["blockers"] = ["source_orphan_preview_not_available"]
        return row
    if not _append_stage(
        row,
        _stage_report_path(output_dir, report_prefix, "07-source-orphan-multiroot-preview"),
        "source_orphan_multiroot_cleanup_preview",
        preview,
        ok_key="ready_for_execute",
    ):
        noop_report = _source_orphan_recovery_noop_report(
            preview,
            actions=actions,
            config=config,
            title=title,
            tmdbid=tmdbid,
            season=season,
            source_roots=_unique_nonempty(
                [
                    str(item.get("path") or "")
                    for item in (preview.get("source_roots") if isinstance(preview.get("source_roots"), list) else [])
                    if isinstance(item, dict)
                ]
            ),
            hlink_roots=_unique_nonempty(
                [
                    str(item.get("path") or "")
                    for item in (preview.get("hlink_roots") if isinstance(preview.get("hlink_roots"), list) else [])
                    if isinstance(item, dict)
                ]
            ),
            strm_root=strm_root,
            expected_count=expected_count,
            expected_min=expected_min,
            expected_max=expected_max,
            required_prefix=required_prefix,
            forbidden_prefixes=forbidden_prefixes,
            cloud_title_path=cloud_title_path,
            cloud_media_storage=cloud_media_storage,
        )
        if noop_report and _append_stage(
            row,
            _stage_report_path(output_dir, report_prefix, "08-no-hash-local-absent-verify"),
            "no_hash_local_absent_noop_verify",
            noop_report,
        ):
            _remove_row_blockers(row, _string_list(preview.get("blockers")))
            _remove_row_blockers(row, _string_list(preview.get("execution_blockers")))
            row["warnings"] = sorted(set(_string_list(row.get("warnings")) + ["source_orphan_cleanup_already_absent_noop"]))
            row["status"] = "already_cleaned_noop"
            return row
        row["status"] = "failed_source_orphan_cleanup_preview"
        return row
    if not approve_delete:
        row["status"] = "source_orphan_cleanup_waiting_for_approval"
        return row
    execute = actions.source_orphan_multiroot_execute(
        preview,
        _config_value(config, "qb_base_url"),
        _config_value(config, "qb_user"),
        _config_value(config, "qb_pass"),
        path_aliases=getattr(config, "path_aliases", {}) or {},
        mv3_base_url=_config_value(config, "mv3_base_url"),
        mv3_token=_config_value(config, "mv3_token"),
        mv3_auth_scheme=_config_value(config, "mv3_auth_scheme") or "x-api-key",
    )
    if not _append_stage(
        row,
        _stage_report_path(output_dir, report_prefix, "08-source-orphan-multiroot-execute"),
        "source_orphan_multiroot_cleanup_execute",
        execute,
    ):
        row["status"] = "failed_source_orphan_cleanup_execute"
        return row
    row["status"] = "cleanup_executed"
    return row


def _stage_report(item: Dict[str, object], stage_name: str) -> Dict[str, object]:
    stages = item.get("stages") if isinstance(item.get("stages"), list) else []
    for stage in reversed(stages):
        if not isinstance(stage, dict) or str(stage.get("stage") or "") != stage_name:
            continue
        output = str(stage.get("output") or "")
        if not output:
            return {}
        try:
            data = json.loads(Path(output).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def _expected_range_from_execute_report(report: Dict[str, object], expected_count: int) -> Tuple[int, int]:
    verification = report.get("verification") if isinstance(report.get("verification"), dict) else {}
    strm_report = verification.get("strm") if isinstance(verification.get("strm"), dict) else {}
    expected = strm_report.get("expected") if isinstance(strm_report.get("expected"), dict) else {}
    expected_min = int(expected.get("episode_min") or 0)
    expected_max = int(expected.get("episode_max") or 0)
    if not expected_min:
        expected_min = 1 if expected_count else 0
    if not expected_max:
        expected_max = expected_count
    return expected_min, expected_max


def _ready_expected_updates(expected_update_plan: Dict[str, object]) -> Dict[Tuple[int, int], Dict[str, object]]:
    updates: Dict[Tuple[int, int], Dict[str, object]] = {}
    for item in expected_update_plan.get("items", []):
        if not isinstance(item, dict) or item.get("status") != "ready_for_expected_update":
            continue
        tmdbid = int(item.get("tmdbid") or 0)
        season = int(item.get("season") or 0)
        episodes = _int_list(item.get("new_expected_episodes"))
        if tmdbid <= 0 or season <= 0 or not episodes:
            continue
        updates[(tmdbid, season)] = item
    return updates


def _finalize_identity_key(item: Dict[str, object]) -> Tuple[int, int]:
    return (int(item.get("tmdbid") or 0), int(item.get("season") or 0))


def _finalize_item_with_expected_update(
    item: Dict[str, object],
    update: Dict[str, object],
    *,
    host_strm_root: str = "",
    mp_strm_root: str = "",
    service_strm_root: str = "",
) -> Dict[str, object]:
    row = dict(item)
    episodes = _int_list(update.get("new_expected_episodes"))
    expected_count = int(update.get("new_expected_episode_count") or len(episodes))
    if expected_count <= 0 or not episodes:
        return row
    old_count = int(row.get("expected_episode_count") or 0)
    row["expected_episode_count"] = expected_count
    row["expected_episodes"] = episodes
    row["expected_episode_update"] = {
        "old_expected_episode_count": old_count,
        "new_expected_episode_count": expected_count,
        "source_status": str(update.get("status") or ""),
        "method": "finalize_remediation_expected_update",
    }
    applied_paths = _apply_finalize_update_paths(
        row,
        update,
        host_strm_root=host_strm_root,
        mp_strm_root=mp_strm_root,
        service_strm_root=service_strm_root,
    )
    if applied_paths:
        row["expected_episode_update"]["applied_paths"] = applied_paths
    if row.get("status") == "planned_finalize":
        context = row.get("command_context") if isinstance(row.get("command_context"), dict) else {}
        row["commands"] = _finalize_commands(
            title=str(row.get("title") or ""),
            tmdbid=int(row.get("tmdbid") or 0),
            season=int(row.get("season") or 0),
            expected_count=expected_count,
            expected_episodes=episodes,
            hlink_root=str(row.get("hlink_root") or ""),
            strm_root=str(row.get("strm_root") or ""),
            mp_root=str(row.get("mp_strm_root") or row.get("service_strm_root") or row.get("strm_root") or ""),
            service_root=str(row.get("service_strm_root") or row.get("strm_root") or ""),
            cloud_title_path=str(row.get("cloud_title_path") or ""),
            cloud_required_prefix=str(row.get("required_target_prefix") or row.get("strm_target_prefix") or ""),
            forbidden_target_prefixes=_string_list(row.get("forbidden_target_prefixes")),
            env_file=str(context.get("env_file") or ""),
            embedded_subtitle_policy=str(
                context.get("embedded_subtitle_policy") or row.get("embedded_subtitle_policy") or "auto"
            ),
            report_prefix=str(
                context.get("report_prefix")
                or _report_prefix(str(row.get("title") or ""), int(row.get("tmdbid") or 0), int(row.get("season") or 0))
            ),
        )
    return row


def _apply_finalize_update_paths(
    row: Dict[str, object],
    update: Dict[str, object],
    *,
    host_strm_root: str = "",
    mp_strm_root: str = "",
    service_strm_root: str = "",
) -> Dict[str, str]:
    applied: Dict[str, str] = {}
    cloud_season_path = str(update.get("cloud_season_path") or update.get("cloud_media_path") or "").rstrip("/")
    if cloud_season_path:
        row["cloud_media_path"] = cloud_season_path
        row["strm_target_prefix"] = cloud_season_path
        row["required_target_prefix"] = cloud_season_path
        title_path = _cloud_title_path_from_cloud_path(cloud_season_path)
        if title_path:
            row["cloud_title_path"] = title_path
        applied["cloud_season_path"] = cloud_season_path

    update_strm_root = str(update.get("strm_root") or "").rstrip("/")
    if update_strm_root:
        row["strm_root"] = update_strm_root
        applied["strm_root"] = update_strm_root

    effective_host_root = host_strm_root
    if mp_strm_root:
        mp_root = _map_strm_root(str(row.get("strm_root") or ""), effective_host_root, mp_strm_root)
        row["mp_strm_root"] = mp_root
        applied["mp_strm_root"] = mp_root

    if service_strm_root:
        service_root = _map_strm_root(str(row.get("strm_root") or ""), effective_host_root, service_strm_root)
        row["service_strm_root"] = service_root
        applied["service_strm_root"] = service_root

    return applied


def _finalize_exception_row(item: Dict[str, object], output_dir: Path, exc: Exception) -> Dict[str, object]:
    title = str(item.get("title") or "")
    tmdbid = int(item.get("tmdbid") or 0)
    season = int(item.get("season") or 0)
    context = item.get("command_context") if isinstance(item.get("command_context"), dict) else {}
    report_prefix = str(context.get("report_prefix") or "") or _report_prefix(title, tmdbid, season)
    error_type = type(exc).__name__
    message = str(exc)
    report = {
        "mode": "batch-finalize-item-exception",
        "ok": False,
        "title": title,
        "tmdbid": tmdbid,
        "season": season,
        "error_type": error_type,
        "message": message,
        "blockers": ["finalize_item_exception"],
        "warnings": [f"{error_type}: {message}" if message else error_type],
        "safety": "exception captured as a per-item finalize failure; no qBittorrent action or filesystem deletion is performed",
    }
    output_path = _stage_report_path(output_dir, report_prefix, "00-finalize-exception")
    _write_json(output_path, report)
    return {
        "status": "failed_finalize_exception",
        "title": title,
        "tmdbid": tmdbid,
        "season": season,
        "expected_episode_count": int(item.get("expected_episode_count") or 0),
        "source_paths": _string_list(item.get("source_paths")),
        "source_qb_hashes": _string_list(item.get("source_qb_hashes")),
        "hlink_root": str(item.get("hlink_root") or ""),
        "strm_root": str(item.get("strm_root") or ""),
        "mp_strm_root": str(item.get("mp_strm_root") or item.get("service_strm_root") or item.get("strm_root") or ""),
        "service_strm_root": str(item.get("service_strm_root") or item.get("strm_root") or ""),
        "cloud_title_path": str(item.get("cloud_title_path") or ""),
        "cloud_season_path": str(item.get("cloud_media_path") or item.get("strm_target_prefix") or ""),
        "required_target_prefix": str(item.get("strm_target_prefix") or item.get("required_target_prefix") or ""),
        "blockers": ["finalize_item_exception"],
        "warnings": [f"{error_type}: {message}" if message else error_type],
        "stages": [
            {
                "stage": "finalize_item_exception",
                "ok": False,
                "output": str(output_path),
                "mode": report["mode"],
                "blockers": report["blockers"],
                "warnings": report["warnings"],
            }
        ],
    }


def _finalize_run_candidates(
    finalize_plan: Dict[str, object],
    title_filters: Sequence[str],
    manual_exclusions: Sequence[Dict[str, object]],
) -> Tuple[List[Dict[str, object]], List[Dict[str, object]]]:
    rows: List[Dict[str, object]] = []
    excluded_rows: List[Dict[str, object]] = []
    lowered_filters = [item.lower() for item in title_filters]
    for item in finalize_plan.get("items", []):
        if not isinstance(item, dict):
            continue
        if item.get("status") != "planned_finalize":
            continue
        title = str(item.get("title") or "")
        if lowered_filters and not any(value in title.lower() for value in lowered_filters):
            continue
        exclusion = match_manual_exclusion(item, manual_exclusions)
        if exclusion:
            excluded_rows.append(_finalize_run_manual_exclusion_row(item, exclusion))
            continue
        rows.append(item)
    return rows, excluded_rows


def _run_finalize_item(
    item: Dict[str, object],
    *,
    output_dir: Path,
    config: object,
    execute_scrape: bool,
    approve_cloud_duplicate_delete: bool,
    approve_emby_stale_delete: bool,
    approve_delete: bool,
    approve_source_orphan_delete: bool,
    min_seed_days: int,
    cloud_media_storage: str,
    timeout: int,
    scrape_timeout: int,
    nfo_min_chinese_ratio: float,
    nfo_sample_limit: int,
    embedded_subtitle_probe_binary: str,
    embedded_subtitle_probe_timeout: int,
    embedded_subtitle_policy: str,
    actions: BatchFinalizeActions,
) -> Dict[str, object]:
    title = str(item.get("title") or "")
    tmdbid = int(item.get("tmdbid") or 0)
    season = int(item.get("season") or 0)
    expected_count = int(item.get("expected_episode_count") or 0)
    expected_episodes = _int_list(item.get("expected_episodes"))
    expected_min = min(expected_episodes) if expected_episodes else 1
    expected_max = max(expected_episodes) if expected_episodes else expected_count
    source_paths = _string_list(item.get("source_paths"))
    hlink_root = _preferred_hlink_root(item, source_paths)
    source_qb_hashes = _string_list(item.get("source_qb_hashes"))
    strm_root = str(item.get("strm_root") or "").rstrip("/")
    mp_root = str(item.get("mp_strm_root") or item.get("service_strm_root") or strm_root).rstrip("/")
    service_root = str(item.get("service_strm_root") or strm_root).rstrip("/")
    planned_required_prefix = str(item.get("required_target_prefix") or "")
    forbidden_prefixes = _string_list(item.get("forbidden_target_prefixes"))
    planned_cloud_title_path = str(item.get("cloud_title_path") or "").rstrip("/")
    actual_required_prefix = str(item.get("strm_target_prefix") or "").rstrip("/")
    detected_required_prefix = _detect_single_strm_target_prefix(strm_root)
    if not actual_required_prefix and detected_required_prefix:
        actual_required_prefix = detected_required_prefix
    derived_required_prefix = _cloud_target_prefix_from_strm_root(strm_root)
    derived_cloud_title_path = _cloud_title_path_from_strm_root(strm_root)
    required_prefix = actual_required_prefix or derived_required_prefix or planned_required_prefix
    cloud_title_path = _cloud_title_path_from_cloud_path(actual_required_prefix) or derived_cloud_title_path or planned_cloud_title_path
    cloud_season_path = actual_required_prefix or derived_required_prefix or str(item.get("cloud_media_path") or "").rstrip("/") or required_prefix
    if cloud_season_path and not _cloud_path_looks_like_season(cloud_season_path):
        cloud_season_path = f"{cloud_season_path}/Season {season}"
    report_prefix = str((item.get("command_context") or {}).get("report_prefix") if isinstance(item.get("command_context"), dict) else "") or _report_prefix(title, tmdbid, season)

    row: Dict[str, object] = {
        "status": "running",
        "title": title,
        "tmdbid": tmdbid,
        "season": season,
        "expected_episode_count": expected_count,
        "source_paths": source_paths,
        "source_qb_hashes": source_qb_hashes,
        "hlink_root": hlink_root,
        "strm_root": strm_root,
        "mp_strm_root": mp_root,
        "service_strm_root": service_root,
        "cloud_title_path": cloud_title_path,
        "cloud_season_path": cloud_season_path,
        "required_target_prefix": required_prefix,
        "strm_target_prefix": actual_required_prefix,
        "planned_cloud_title_path": planned_cloud_title_path,
        "planned_required_target_prefix": planned_required_prefix,
        "stages": [],
        "blockers": [],
        "warnings": [],
        "embedded_subtitle_policy": _normalize_embedded_subtitle_policy(embedded_subtitle_policy),
    }

    if not _append_stage(
        row,
        _stage_report_path(output_dir, report_prefix, "01-strm-verify"),
        "strm_verify",
        actions.verify_strm(
            title=title,
            strm_roots=[strm_root],
            expected_episode_count=expected_count,
            expected_episode_min=expected_min,
            expected_episode_max=expected_max,
            required_target_prefix=required_prefix,
            forbidden_target_prefixes=forbidden_prefixes,
        ),
    ):
        row["status"] = "failed_strm_verify"
        return row

    if cloud_season_path and _config_value(config, "mv3_base_url") and _config_value(config, "mv3_token"):
        mv3_auth_scheme = _config_value(config, "mv3_auth_scheme") or "x-api-key"
        dup_optional = {"auth_scheme": mv3_auth_scheme} if (mv3_auth_scheme != "x-api-key" or _accepts_kwarg(actions.cloud_duplicate_cleanup, "auth_scheme")) else {}
        duplicate_preview = actions.cloud_duplicate_cleanup(
            _config_value(config, "mv3_base_url"),
            _config_value(config, "mv3_token"),
            season_path=cloud_season_path,
            strm_root=strm_root,
            expected_episode_count=expected_count,
            storage=cloud_media_storage,
            timeout=timeout,
            approve_delete=False,
            expected_delete_count=-1,
            **dup_optional,
        )
        if not _append_stage(
            row,
            _stage_report_path(output_dir, report_prefix, "02-cloud-duplicate-preview"),
            "mv3_cloud_duplicate_video_cleanup_preview",
            duplicate_preview,
        ):
            row["status"] = "failed_cloud_duplicate_preview"
            return row
        duplicate_count = _duplicate_delete_count(duplicate_preview)
        row["cloud_duplicate_video_count"] = duplicate_count
        if duplicate_count > 0:
            if not approve_cloud_duplicate_delete:
                row["status"] = "cloud_duplicate_cleanup_waiting_for_approval"
                row["blockers"] = sorted(set(_string_list(row.get("blockers")) + ["cloud_duplicate_delete_approval_required"]))
                return row
            duplicate_execute = actions.cloud_duplicate_cleanup(
                _config_value(config, "mv3_base_url"),
                _config_value(config, "mv3_token"),
                season_path=cloud_season_path,
                strm_root=strm_root,
                expected_episode_count=expected_count,
                storage=cloud_media_storage,
                timeout=timeout,
                approve_delete=True,
                expected_delete_count=duplicate_count,
                **dup_optional,
            )
            if not _append_stage(
                row,
                _stage_report_path(output_dir, report_prefix, "03-cloud-duplicate-execute"),
                "mv3_cloud_duplicate_video_cleanup_execute",
                duplicate_execute,
            ):
                row["status"] = "failed_cloud_duplicate_execute"
                return row
            duplicate_verify = actions.cloud_duplicate_cleanup(
                _config_value(config, "mv3_base_url"),
                _config_value(config, "mv3_token"),
                season_path=cloud_season_path,
                strm_root=strm_root,
                expected_episode_count=expected_count,
                storage=cloud_media_storage,
                timeout=timeout,
                approve_delete=False,
                expected_delete_count=-1,
                **dup_optional,
            )
            if not _append_stage(
                row,
                _stage_report_path(output_dir, report_prefix, "04-cloud-duplicate-postcheck"),
                "mv3_cloud_duplicate_video_cleanup_postcheck",
                duplicate_verify,
            ):
                row["status"] = "failed_cloud_duplicate_postcheck"
                return row
            post_duplicate_count = _duplicate_delete_count(duplicate_verify)
            row["cloud_duplicate_video_count_after_cleanup"] = post_duplicate_count
            if post_duplicate_count > 0:
                row["status"] = "failed_cloud_duplicate_postcheck"
                row["blockers"] = sorted(set(_string_list(row.get("blockers")) + ["cloud_duplicate_videos_remain"]))
                return row
            if not _append_stage(
                row,
                _stage_report_path(output_dir, report_prefix, "05-strm-verify-after-cloud-duplicate-cleanup"),
                "strm_verify_after_cloud_duplicate_cleanup",
                actions.verify_strm(
                    title=title,
                    strm_roots=[strm_root],
                    expected_episode_count=expected_count,
                    expected_episode_min=expected_min,
                    expected_episode_max=expected_max,
                    required_target_prefix=required_prefix,
                    forbidden_target_prefixes=forbidden_prefixes,
                ),
            ):
                row["status"] = "failed_strm_verify_after_cloud_duplicate_cleanup"
                return row

    policy = _normalize_embedded_subtitle_policy(embedded_subtitle_policy)
    if policy == "disabled":
        row["warnings"] = sorted(set(_string_list(row.get("warnings")) + ["embedded_subtitle_gate_disabled"]))
    else:
        if not _append_stage(
            row,
            _stage_report_path(output_dir, report_prefix, "06-embedded-subtitle"),
            "strm_embedded_subtitle_audit",
            actions.audit_embedded_subtitles(
                strm_roots=[strm_root],
                expected_episode_count=expected_count,
                probe_binary=embedded_subtitle_probe_binary,
                probe_timeout=embedded_subtitle_probe_timeout,
                embedded_subtitle_policy=policy,
            ),
        ):
            row["status"] = "failed_embedded_subtitle"
            return row

    if execute_scrape:
        if not _config_value(config, "mp_base_url") or not _config_value(config, "mp_token"):
            return _finish_missing_credentials(row, "mp_credentials_required", "failed_mp_scrape")
        scrape_report = actions.scrape_mp_strm(
            _config_value(config, "mp_base_url"),
            _config_value(config, "mp_token"),
            strm_path=strm_root,
            mp_path=mp_root,
            storage="local",
            item_type="dir",
            timeout=scrape_timeout,
        )
    else:
        scrape_report = {
            "mode": "mp-scrape-strm-result",
            "ok": True,
            "skipped": True,
            "reason": "execute_scrape_not_requested",
            "strm_path": strm_root,
            "mp_path": mp_root,
            "safety": "MoviePilot scrape skipped because execute_scrape was not requested",
        }
    if not _append_stage(row, _stage_report_path(output_dir, report_prefix, "02-mp-scrape-strm"), "mp_scrape_strm", scrape_report):
        if not _mp_scrape_timeout_report(scrape_report):
            row["status"] = "failed_mp_scrape"
            return row
        _remove_row_blockers(row, _string_list(scrape_report.get("blockers")))
        row["warnings"] = sorted(set(_string_list(row.get("warnings")) + ["mp_scrape_timeout_continuing_to_nfo_audit"]))

    if not _append_stage(
        row,
        _stage_report_path(output_dir, report_prefix, "03-nfo-language"),
        "strm_nfo_language_audit",
        actions.audit_nfo_language(
            strm_roots=[strm_root],
            min_chinese_ratio=nfo_min_chinese_ratio,
            sample_limit=nfo_sample_limit,
            expected_nfo_count=expected_count,
        ),
    ):
        row["status"] = "failed_nfo_language"
        return row

    if not _config_value(config, "emby_base_url") or not _config_value(config, "emby_key"):
        return _finish_missing_credentials(row, "emby_credentials_required", "failed_emby_media_updated")
    if not _append_stage(
        row,
        _stage_report_path(output_dir, report_prefix, "04-emby-media-updated"),
        "emby_media_updated_verify",
        actions.emby_media_updated(
            _config_value(config, "emby_base_url"),
            _config_value(config, "emby_key"),
            title=title,
            updated_paths=_emby_media_updated_paths(service_root),
            stale_path_prefixes=[],
            strm_path_prefixes=[service_root],
            update_type="Created",
            expected_strm_records=0,
            expected_episode_count=expected_count,
            expected_episode_min=expected_min,
            expected_episode_max=expected_max,
            library_db_path=_config_value(config, "emby_library_db_path"),
            verify_poll_seconds=3.0,
            verify_max_wait_seconds=45,
            timeout=timeout,
        ),
    ):
        row["status"] = "failed_emby_media_updated"
        return row

    if not _config_value(config, "qb_base_url"):
        return _finish_missing_credentials(row, "qb_credentials_required", "failed_cleanup_preview")
    cleanup_preview = actions.cleanup_preview(
        title=title.split(" (", 1)[0].strip() or title,
        hlink_root=hlink_root,
        strm_root=strm_root,
        expected_tmdbid=tmdbid,
        expected_episode_count=expected_count,
        expected_episode_min=expected_min,
        expected_episode_max=expected_max,
        qb_base_url=_config_value(config, "qb_base_url"),
        qb_user=_config_value(config, "qb_user"),
        qb_pass=_config_value(config, "qb_pass"),
        path_aliases=getattr(config, "path_aliases", {}) or {},
        min_seed_days=min_seed_days,
        required_target_prefix=required_prefix,
        forbidden_target_prefixes=forbidden_prefixes,
        mv3_base_url=_config_value(config, "mv3_base_url"),
        mv3_token=_config_value(config, "mv3_token"),
        mv3_auth_scheme=_config_value(config, "mv3_auth_scheme") or "x-api-key",
        cloud_media_path=cloud_title_path,
        cloud_media_storage=cloud_media_storage,
    )
    if not _append_stage(
        row,
        _stage_report_path(output_dir, report_prefix, "05-cloud-hlink-cleanup-preview"),
        "cloud_hlink_cleanup_preview",
        cleanup_preview,
        ok_key="ready_for_execute",
    ):
        noop_report = _already_cleaned_noop_report(
            row,
            cleanup_preview,
            actions=actions,
            config=config,
            title=title,
            tmdbid=tmdbid,
            source_paths=source_paths,
            source_qb_hashes=source_qb_hashes,
            hlink_root=hlink_root,
            strm_root=strm_root,
            expected_count=expected_count,
            expected_min=expected_min,
            expected_max=expected_max,
            required_prefix=required_prefix,
            forbidden_prefixes=forbidden_prefixes,
            cloud_title_path=cloud_title_path,
            cloud_media_storage=cloud_media_storage,
            min_seed_days=min_seed_days,
            timeout=timeout,
        )
        if noop_report:
            if _append_stage(
                row,
                _stage_report_path(output_dir, report_prefix, _noop_stage_suffix(noop_report)),
                _noop_stage_name(noop_report),
                noop_report,
            ):
                _remove_row_blockers(row, _string_list(cleanup_preview.get("blockers")))
                _remove_row_blockers(row, _string_list(cleanup_preview.get("execution_blockers")))
                row["warnings"] = sorted(set(_string_list(row.get("warnings")) + ["local_cleanup_already_absent_noop"]))
                row["status"] = "already_cleaned_noop"
                return row
        row["status"] = "failed_cleanup_preview"
        return row

    emby_stale_prefixes = _emby_stale_path_prefixes(hlink_root)
    if approve_emby_stale_delete and emby_stale_prefixes and _config_value(config, "emby_library_db_path"):
        for stale_prefix in emby_stale_prefixes:
            stale_delete = actions.emby_delete_stale(
                _config_value(config, "emby_base_url"),
                _config_value(config, "emby_key"),
                title=title,
                stale_path_prefixes=[stale_prefix],
                stale_host_prefix=stale_prefix,
                delete_scope="season" if _cloud_path_looks_like_season(stale_prefix) else "root",
                allow_season_duplicate_replacement=False,
                strm_filesystem_roots=[],
                required_target_prefix="",
                forbidden_target_prefixes=[],
                strm_path_prefixes=[_series_service_root(service_root)],
                expected_episode_count=expected_count,
                expected_episode_min=expected_min,
                expected_episode_max=expected_max,
                library_db_path=_config_value(config, "emby_library_db_path"),
                timeout=timeout,
            )
            if not _append_stage(
                row,
                _stage_report_path(output_dir, report_prefix, f"05-emby-delete-stale-{_safe_stage_suffix(stale_prefix)}"),
                "emby_delete_stale_paths",
                stale_delete,
            ):
                if _string_list(stale_delete.get("blockers")) == ["stale_root_item_not_found"]:
                    continue
                row["status"] = "failed_emby_delete_stale"
                return row
        if not _append_stage(
            row,
            _stage_report_path(output_dir, report_prefix, "05-emby-media-updated-after-stale-delete"),
            "emby_media_updated_verify_after_stale_delete",
            actions.emby_media_updated(
                _config_value(config, "emby_base_url"),
                _config_value(config, "emby_key"),
                title=title,
                updated_paths=_emby_media_updated_paths(service_root),
                stale_path_prefixes=emby_stale_prefixes,
                strm_path_prefixes=[_series_service_root(service_root)],
                update_type="Created",
                expected_strm_records=0,
                expected_episode_count=expected_count,
                expected_episode_min=expected_min,
                expected_episode_max=expected_max,
                library_db_path=_config_value(config, "emby_library_db_path"),
                verify_poll_seconds=3.0,
                verify_max_wait_seconds=45,
                timeout=timeout,
            ),
        ):
            row["status"] = "failed_emby_media_updated_after_stale_delete"
            return row

    if not approve_delete:
        row["status"] = "cleanup_waiting_for_approval"
        return row

    execute_report = actions.cleanup_execute(
        cleanup_preview,
        _config_value(config, "qb_base_url"),
        _config_value(config, "qb_user"),
        _config_value(config, "qb_pass"),
        path_aliases=getattr(config, "path_aliases", {}) or {},
        mv3_base_url=_config_value(config, "mv3_base_url"),
        mv3_token=_config_value(config, "mv3_token"),
        mv3_auth_scheme=_config_value(config, "mv3_auth_scheme") or "x-api-key",
        timeout=timeout,
    )
    if not _append_stage(
        row,
        _stage_report_path(output_dir, report_prefix, "06-cloud-hlink-cleanup-execute"),
        "cloud_hlink_cleanup_execute",
        execute_report,
    ):
        recovery_preview = _source_orphan_recovery_preview(
            execute_report,
            actions=actions,
            config=config,
            title=title,
            tmdbid=tmdbid,
            source_paths=source_paths,
            hlink_root=hlink_root,
            strm_root=strm_root,
            expected_count=expected_count,
            expected_min=expected_min,
            expected_max=expected_max,
            required_prefix=required_prefix,
            forbidden_prefixes=forbidden_prefixes,
            cloud_title_path=cloud_title_path,
            cloud_media_storage=cloud_media_storage,
        )
        if recovery_preview:
            if _append_stage(
                row,
                _stage_report_path(output_dir, report_prefix, "07-source-orphan-multiroot-preview"),
                "source_orphan_multiroot_cleanup_preview",
                recovery_preview,
                ok_key="ready_for_execute",
            ):
                if not approve_source_orphan_delete:
                    _remove_row_blockers(row, _string_list(execute_report.get("blockers")))
                    _remove_row_blockers(row, _string_list((execute_report.get("verification") or {}).get("blockers")) if isinstance(execute_report.get("verification"), dict) else [])
                    row["warnings"] = sorted(set(_string_list(row.get("warnings")) + ["source_orphan_cleanup_waiting_for_approval"]))
                    row["status"] = "source_orphan_cleanup_waiting_for_approval"
                    return row
                recovery_execute = actions.source_orphan_multiroot_execute(
                    recovery_preview,
                    _config_value(config, "qb_base_url"),
                    _config_value(config, "qb_user"),
                    _config_value(config, "qb_pass"),
                    path_aliases=getattr(config, "path_aliases", {}) or {},
                    mv3_base_url=_config_value(config, "mv3_base_url"),
                    mv3_token=_config_value(config, "mv3_token"),
                    mv3_auth_scheme=_config_value(config, "mv3_auth_scheme") or "x-api-key",
                )
                if _append_stage(
                    row,
                    _stage_report_path(output_dir, report_prefix, "08-source-orphan-multiroot-execute"),
                    "source_orphan_multiroot_cleanup_execute",
                    recovery_execute,
                ):
                    _remove_row_blockers(row, _string_list(execute_report.get("blockers")))
                    _remove_row_blockers(row, _string_list((execute_report.get("verification") or {}).get("blockers")) if isinstance(execute_report.get("verification"), dict) else [])
                    row["warnings"] = sorted(set(_string_list(row.get("warnings")) + ["source_orphan_cleanup_recovered_after_qb_hlink_delete"]))
                    row["status"] = "cleanup_executed"
                    return row
                row["status"] = "failed_source_orphan_cleanup_execute"
                return row
        row["status"] = "failed_cleanup_execute"
        return row
    parent_hlink_root = str(PurePosixPath(hlink_root).parent) if hlink_root else ""
    if parent_hlink_root and parent_hlink_root != hlink_root:
        if not _append_stage(
            row,
            _stage_report_path(output_dir, report_prefix, "07-hlink-empty-root-cleanup"),
            "hlink_empty_root_cleanup",
            actions.empty_hlink_root_cleanup(
                title=title,
                hlink_root=parent_hlink_root,
                expected_tmdbid=tmdbid,
                approve_delete=True,
            ),
        ):
            row["status"] = "failed_empty_hlink_root_cleanup"
            return row
    row["status"] = "cleanup_executed"
    return row


def _append_stage(
    row: Dict[str, object],
    output_path: Path,
    stage: str,
    report: Dict[str, object],
    *,
    ok_key: str = "ok",
) -> bool:
    _write_json(output_path, report)
    ok = bool(report.get(ok_key))
    blockers = _string_list(report.get("blockers"))
    warnings = _string_list(report.get("warnings"))
    if stage == "cloud_hlink_cleanup_preview":
        _append_cleanup_preview_diagnostics(row, report)
    row.setdefault("stages", []).append(
        {
            "stage": stage,
            "ok": ok,
            "output": str(output_path),
            "mode": report.get("mode", ""),
            "blockers": blockers,
            "warnings": warnings,
        }
    )
    row["blockers"] = sorted(set(_string_list(row.get("blockers")) + blockers))
    row["warnings"] = sorted(set(_string_list(row.get("warnings")) + warnings))
    return ok


def _source_orphan_recovery_preview(
    execute_report: Dict[str, object],
    *,
    actions: BatchFinalizeActions,
    config: object,
    title: str,
    tmdbid: int,
    source_paths: Sequence[str],
    hlink_root: str,
    strm_root: str,
    expected_count: int,
    expected_min: int,
    expected_max: int,
    required_prefix: str,
    forbidden_prefixes: Sequence[str],
    cloud_title_path: str,
    cloud_media_storage: str,
) -> Dict[str, object]:
    if not _cleanup_execute_left_only_source_videos(execute_report):
        return {}
    verification = execute_report.get("verification") if isinstance(execute_report.get("verification"), dict) else {}
    source_checks = verification.get("source_roots") if isinstance(verification.get("source_roots"), list) else []
    source_roots = _unique_nonempty([str(item.get("path") or "") for item in source_checks if isinstance(item, dict)])
    if not source_roots:
        source_roots = _cleanup_source_root_variants(source_paths, getattr(config, "path_aliases", {}) or {})
    hlink_roots = _cleanup_hlink_root_variants(hlink_root, source_paths)
    if not source_roots:
        return {}
    return actions.source_orphan_multiroot_preview(
        title=title.split(" (", 1)[0].strip() or title,
        source_roots=source_roots,
        strm_root=strm_root,
        expected_tmdbid=tmdbid,
        expected_episode_count=expected_count,
        expected_episode_min=expected_min,
        expected_episode_max=expected_max,
        hlink_roots=hlink_roots,
        qb_base_url=_config_value(config, "qb_base_url"),
        qb_user=_config_value(config, "qb_user"),
        qb_pass=_config_value(config, "qb_pass"),
        path_aliases=getattr(config, "path_aliases", {}) or {},
        required_target_prefix=required_prefix,
        forbidden_target_prefixes=forbidden_prefixes,
        mv3_base_url=_config_value(config, "mv3_base_url"),
        mv3_token=_config_value(config, "mv3_token"),
        mv3_auth_scheme=_config_value(config, "mv3_auth_scheme") or "x-api-key",
        cloud_media_path=cloud_title_path,
        cloud_media_storage=cloud_media_storage,
    )


def _source_orphan_recovery_noop_report(
    preview: Dict[str, object],
    *,
    actions: BatchFinalizeActions,
    config: object,
    title: str,
    tmdbid: int,
    season: int,
    source_roots: Sequence[str],
    hlink_roots: Sequence[str],
    strm_root: str,
    expected_count: int,
    expected_min: int,
    expected_max: int,
    required_prefix: str,
    forbidden_prefixes: Sequence[str],
    cloud_title_path: str,
    cloud_media_storage: str,
) -> Dict[str, object]:
    blockers = set(_string_list(preview.get("blockers")) + _string_list(preview.get("execution_blockers")))
    if blockers != {"source_root_missing", "source_video_count_mismatch"}:
        return {}
    if not source_roots or not hlink_roots:
        return {}
    return actions.no_hash_local_absent_verify(
        title=title,
        source_roots=source_roots,
        hlink_roots=hlink_roots,
        strm_roots=[strm_root],
        expected_tmdbid=tmdbid,
        expected_season=season,
        expected_episode_count=expected_count,
        expected_episode_min=expected_min,
        expected_episode_max=expected_max,
        qb_base_url=_config_value(config, "qb_base_url"),
        qb_user=_config_value(config, "qb_user"),
        qb_pass=_config_value(config, "qb_pass"),
        mp_base_url=_config_value(config, "mp_base_url"),
        mp_token=_config_value(config, "mp_token"),
        path_aliases=getattr(config, "path_aliases", {}) or {},
        expected_title_contains=title.split(" (", 1)[0].strip() or title,
        expected_title_tokens=[],
        required_target_prefix=required_prefix,
        forbidden_target_prefixes=forbidden_prefixes,
        mv3_base_url=_config_value(config, "mv3_base_url"),
        mv3_token=_config_value(config, "mv3_token"),
        mv3_auth_scheme=_config_value(config, "mv3_auth_scheme") or "x-api-key",
        cloud_media_path=cloud_title_path,
        cloud_media_storage=cloud_media_storage,
    )


def _cleanup_execute_left_only_source_videos(report: Dict[str, object]) -> bool:
    if str(report.get("mode") or "") != "cloud-hlink-cleanup-execute":
        return False
    blockers = set(_string_list(report.get("blockers")))
    if blockers != {"source_root_still_contains_video_files"}:
        return False
    qb_delete = report.get("qb_delete") if isinstance(report.get("qb_delete"), dict) else {}
    hlink_delete = report.get("hlink_delete") if isinstance(report.get("hlink_delete"), dict) else {}
    verification = report.get("verification") if isinstance(report.get("verification"), dict) else {}
    if not qb_delete.get("ok") or not hlink_delete.get("ok"):
        return False
    if bool(verification.get("hlink_exists")):
        return False
    if verification.get("qb_remaining"):
        return False
    source_checks = verification.get("source_roots") if isinstance(verification.get("source_roots"), list) else []
    return any(isinstance(item, dict) and int(item.get("video_count") or 0) > 0 for item in source_checks)


def _mp_scrape_timeout_report(report: Dict[str, object]) -> bool:
    scrape = report.get("scrape") if isinstance(report.get("scrape"), dict) else {}
    if str(scrape.get("error_type") or "") == "TimeoutError":
        return True
    response = scrape.get("response") if isinstance(scrape.get("response"), dict) else {}
    return "timed out" in str(response.get("message") or "").lower()


def _remove_row_blockers(row: Dict[str, object], blockers: List[str]) -> None:
    if not blockers:
        return
    removable = set(blockers)
    row["blockers"] = [blocker for blocker in _string_list(row.get("blockers")) if blocker not in removable]


def _append_cleanup_preview_diagnostics(row: Dict[str, object], report: Dict[str, object]) -> None:
    filesystem = report.get("filesystem") if isinstance(report.get("filesystem"), dict) else {}
    source_roots = filesystem.get("source_roots") if isinstance(filesystem.get("source_roots"), list) else []
    samples: List[str] = []
    blocked_roots: List[Dict[str, object]] = []
    for source_root in source_roots:
        if not isinstance(source_root, dict):
            continue
        sample = _string_list(source_root.get("unlinked_video_sample"))
        if sample:
            samples.extend(sample)
        if bool(source_root.get("blocked")):
            blocked_roots.append(
                {
                    "path": str(source_root.get("path") or ""),
                    "video_count": int(source_root.get("video_count") or 0),
                    "linked_hlink_video_count": int(source_root.get("linked_hlink_video_count") or 0),
                    "unlinked_video_sample": sample,
                }
            )
    if samples:
        row["cleanup_unlinked_video_sample"] = sorted(set(samples))
    if blocked_roots:
        row["cleanup_blocked_source_roots"] = blocked_roots


_ALREADY_CLEANED_CLEANUP_BLOCKERS = {
    "hlink_root_missing",
    "hlink_episode_signal_missing",
    "hlink_expected_episodes_missing",
    "qb_match_required",
}


def _already_cleaned_noop_report(
    row: Dict[str, object],
    cleanup_preview: Dict[str, object],
    *,
    actions: BatchFinalizeActions,
    config: object,
    title: str,
    tmdbid: int,
    source_paths: Sequence[str],
    source_qb_hashes: Sequence[str],
    hlink_root: str,
    strm_root: str,
    expected_count: int,
    expected_min: int,
    expected_max: int,
    required_prefix: str,
    forbidden_prefixes: Sequence[str],
    cloud_title_path: str,
    cloud_media_storage: str,
    min_seed_days: int,
    timeout: int,
) -> Dict[str, object]:
    cleanup_blockers = set(_string_list(cleanup_preview.get("blockers")) + _string_list(cleanup_preview.get("execution_blockers")))
    if not cleanup_blockers or not cleanup_blockers.issubset(_ALREADY_CLEANED_CLEANUP_BLOCKERS):
        return {}
    hashes = _valid_full_hashes(source_qb_hashes)
    source_roots = _cleanup_source_root_variants(source_paths, getattr(config, "path_aliases", {}) or {})
    hlink_roots = _cleanup_hlink_root_variants(hlink_root, source_paths)
    if not source_roots or not hlink_roots:
        return {}
    if not hashes:
        return _already_cleaned_no_hash_absent_report(
            actions=actions,
            config=config,
            title=title,
            tmdbid=tmdbid,
            source_roots=source_roots,
            hlink_roots=hlink_roots,
            strm_root=strm_root,
            expected_count=expected_count,
            expected_min=expected_min,
            expected_max=expected_max,
            required_prefix=required_prefix,
            forbidden_prefixes=forbidden_prefixes,
            cloud_title_path=cloud_title_path,
            cloud_media_storage=cloud_media_storage,
            timeout=timeout,
        )
    report = actions.qb_orphan_preview(
        title=title,
        expected_hashes=hashes,
        source_roots=source_roots,
        hlink_roots=hlink_roots,
        strm_roots=[strm_root],
        expected_tmdbid=tmdbid,
        expected_episode_count=expected_count,
        expected_episode_min=expected_min,
        expected_episode_max=expected_max,
        qb_base_url=_config_value(config, "qb_base_url"),
        qb_user=_config_value(config, "qb_user"),
        qb_pass=_config_value(config, "qb_pass"),
        mp_base_url=_config_value(config, "mp_base_url"),
        mp_token=_config_value(config, "mp_token"),
        path_aliases=getattr(config, "path_aliases", {}) or {},
        expected_title_contains=title.split(" (", 1)[0].strip() or title,
        min_seed_days=min_seed_days,
        required_target_prefix=required_prefix,
        forbidden_target_prefixes=forbidden_prefixes,
        mv3_base_url=_config_value(config, "mv3_base_url"),
        mv3_token=_config_value(config, "mv3_token"),
        mv3_auth_scheme=_config_value(config, "mv3_auth_scheme") or "x-api-key",
        cloud_media_path=cloud_title_path,
        cloud_media_storage=cloud_media_storage,
        timeout=timeout,
    )
    blockers = set(_string_list(report.get("blockers")))
    qb = report.get("qbittorrent") if isinstance(report.get("qbittorrent"), dict) else {}
    fs = report.get("filesystem") if isinstance(report.get("filesystem"), dict) else {}
    source_checks = fs.get("source_roots") if isinstance(fs.get("source_roots"), list) else []
    hlink_checks = fs.get("hlink_roots") if isinstance(fs.get("hlink_roots"), list) else []
    strm = report.get("strm") if isinstance(report.get("strm"), dict) else {}
    cloud_media = report.get("cloud_media") if isinstance(report.get("cloud_media"), dict) else {}
    safe_absent = (
        blockers == {"qb_torrent_not_found"}
        and sorted(_string_list(qb.get("missing_hashes"))) == sorted(hashes)
        and not _roots_contain_videos(source_checks)
        and not _roots_contain_videos(hlink_checks)
        and bool(strm.get("ok"))
        and bool(cloud_media.get("ok", True))
    )
    if not safe_absent:
        return report
    enriched = dict(report)
    enriched["ok"] = True
    enriched["ready_for_execute"] = False
    enriched["noop"] = True
    enriched["blockers"] = []
    enriched["original_blockers"] = sorted(blockers)
    enriched["warnings"] = sorted(set(_string_list(report.get("warnings")) + ["qb_task_source_hlink_already_absent"]))
    enriched["safety"] = (
        "readonly no-op cleanup verification; expected qB hashes are already absent, source/hlink roots contain no videos, "
        "and STRM/cloud gates remain valid. No qBittorrent action or filesystem deletion is performed"
    )
    return enriched


def _already_cleaned_no_hash_absent_report(
    *,
    actions: BatchFinalizeActions,
    config: object,
    title: str,
    tmdbid: int,
    source_roots: Sequence[str],
    hlink_roots: Sequence[str],
    strm_root: str,
    expected_count: int,
    expected_min: int,
    expected_max: int,
    required_prefix: str,
    forbidden_prefixes: Sequence[str],
    cloud_title_path: str,
    cloud_media_storage: str,
    timeout: int,
) -> Dict[str, object]:
    report = actions.no_hash_local_absent_verify(
        title=title,
        source_roots=source_roots,
        hlink_roots=hlink_roots,
        strm_roots=[strm_root],
        expected_tmdbid=tmdbid,
        expected_season=0,
        expected_episode_count=expected_count,
        expected_episode_min=expected_min,
        expected_episode_max=expected_max,
        qb_base_url=_config_value(config, "qb_base_url"),
        qb_user=_config_value(config, "qb_user"),
        qb_pass=_config_value(config, "qb_pass"),
        mp_base_url=_config_value(config, "mp_base_url"),
        mp_token=_config_value(config, "mp_token"),
        path_aliases=getattr(config, "path_aliases", {}) or {},
        expected_title_contains=title.split(" (", 1)[0].strip() or title,
        expected_title_tokens=[],
        required_target_prefix=required_prefix,
        forbidden_target_prefixes=forbidden_prefixes,
        mv3_base_url=_config_value(config, "mv3_base_url"),
        mv3_token=_config_value(config, "mv3_token"),
        mv3_auth_scheme=_config_value(config, "mv3_auth_scheme") or "x-api-key",
        cloud_media_path=cloud_title_path,
        cloud_media_storage=cloud_media_storage,
        timeout=timeout,
    )
    if not report.get("ok"):
        return report
    enriched = dict(report)
    enriched["ready_for_execute"] = False
    enriched["noop"] = True
    enriched["warnings"] = sorted(set(_string_list(report.get("warnings")) + ["no_hash_local_cleanup_already_absent"]))
    enriched["safety"] = (
        "readonly no-op cleanup verification; no qB hash was available, but qB/MP title/path absence, "
        "source/hlink absence, STRM, and cloud sidecar gates passed. No qBittorrent action or filesystem deletion is performed"
    )
    return enriched


def _noop_stage_name(report: Dict[str, object]) -> str:
    if report.get("mode") == "no-hash-local-absent-verify":
        return "no_hash_local_absent_noop_verify"
    return "qb_orphan_noop_preview"


def _noop_stage_suffix(report: Dict[str, object]) -> str:
    if report.get("mode") == "no-hash-local-absent-verify":
        return "05-no-hash-local-absent-verify"
    return "05-qb-orphan-noop-preview"


def _roots_contain_videos(rows: Sequence[object]) -> bool:
    return any(isinstance(row, dict) and int(row.get("video_count") or 0) > 0 for row in rows)


def _valid_full_hashes(values: Sequence[str]) -> List[str]:
    hashes: List[str] = []
    for value in values:
        token = str(value or "").strip().lower()
        if re.match(r"^[a-f0-9]{32,64}$", token) and token not in hashes:
            hashes.append(token)
    return hashes


def _unique_nonempty(values: Sequence[str]) -> List[str]:
    result: List[str] = []
    for value in values:
        cleaned = str(value or "").rstrip("/")
        if cleaned and cleaned not in result:
            result.append(cleaned)
    return result


def _cleanup_source_root_variants(source_paths: Sequence[str], aliases: Dict[str, str]) -> List[str]:
    variants: List[str] = []
    for path in source_paths:
        for value in _path_alias_variants(str(path or "").rstrip("/"), aliases):
            if value and value not in variants:
                variants.append(value)
    return variants


def _cleanup_hlink_root_variants(hlink_root: str, source_paths: Sequence[str]) -> List[str]:
    variants: List[str] = []
    for value in [hlink_root] + [_source_path_to_hlink_variant(path) for path in source_paths]:
        clean = str(value or "").rstrip("/")
        if clean and clean not in variants:
            variants.append(clean)
    return variants


def _source_path_to_hlink_variant(path: str) -> str:
    normalized = str(path or "").rstrip("/")
    if normalized.startswith("/example-source/"):
        return f"/example-hlink/{normalized.removeprefix('/example-source/')}"
    match = re.match(r"^(/volume\d+)/(?:volume\d+/)?TV/(.+)$", normalized)
    if match:
        return f"{match.group(1)}/hlink/TV/{match.group(2)}"
    return ""


def _path_alias_variants(path: str, aliases: Dict[str, str]) -> List[str]:
    if not path:
        return []
    variants = [path]
    for left, right in aliases.items():
        left = str(left or "").rstrip("/")
        right = str(right or "").rstrip("/")
        if not left or not right:
            continue
        for source, target in ((left, right), (right, left)):
            if path == source or path.startswith(source + "/"):
                mapped = target + path[len(source) :]
                if mapped not in variants:
                    variants.append(mapped)
    return variants


def _finish_missing_credentials(row: Dict[str, object], blocker: str, status: str) -> Dict[str, object]:
    row["status"] = status
    row["blockers"] = sorted(set(_string_list(row.get("blockers")) + [blocker]))
    row.setdefault("stages", []).append({"stage": "configuration", "ok": False, "blockers": [blocker]})
    return row


def _duplicate_delete_count(report: Dict[str, object]) -> int:
    delete_plan = report.get("delete_plan") if isinstance(report.get("delete_plan"), dict) else {}
    return int(delete_plan.get("duplicate_video_count") or 0)


def _cloud_path_looks_like_season(path: str) -> bool:
    return bool(re.search(r"(?i)/(?:Season\s*0?\d+|第\s*\d+\s*季)$", str(path or "").rstrip("/")))


def _series_service_root(service_root: str) -> str:
    path = str(service_root or "").rstrip("/")
    if _cloud_path_looks_like_season(path):
        return path.rsplit("/", 1)[0]
    return path


def _emby_media_updated_paths(service_root: str) -> List[str]:
    season_root = str(service_root or "").rstrip("/")
    series_root = _series_service_root(season_root)
    return _unique_nonempty([series_root, season_root])


def _emby_stale_path_prefixes(hlink_root: str, *, include_season: bool = True) -> List[str]:
    service_root = _service_hlink_root(hlink_root)
    if not service_root:
        return []
    if _cloud_path_looks_like_season(service_root):
        return [service_root]
    return [f"{service_root}/Season 1", service_root] if include_season else [service_root]


def _service_hlink_root(hlink_root: str) -> str:
    path = str(hlink_root or "").rstrip("/")
    path = re.sub(r"^/volume(\d+)/volume\1/", r"/volume\1/", path)
    return path


def _safe_stage_suffix(value: str) -> str:
    slug = re.sub(r"[^0-9A-Za-z一-龥]+", "-", value).strip("-")
    return slug[-80:] or "stale"


def _stage_report_path(output_dir: Path, report_prefix: str, stage_name: str) -> Path:
    return output_dir / f"{report_prefix}-{stage_name}.json"


def _write_json(path: Path, report: Dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


def _config_value(config: object, name: str) -> str:
    return str(getattr(config, name, "") or "")


def _accepts_kwarg(func: Callable[..., object], name: str) -> bool:
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == name:
            return True
    return False


def _batch_item(
    cloud_item: Dict[str, object],
    transfer_item: Dict[str, object],
    share_item: Dict[str, object],
    cleanup_preview: Dict[str, object],
    scan_candidates: List[Dict[str, object]],
    *,
    env_file: str,
    cloud_root: str,
    mv3_strm_root: str,
    host_strm_root: str,
    emby_strm_root: str,
    min_candidate_score: int,
    max_auto_size_delta: float,
    required_target_prefix: str,
    forbidden_target_prefixes: Sequence[str],
) -> Dict[str, object]:
    title = str(cloud_item.get("title") or transfer_item.get("title") or "")
    tmdbid = int(cloud_item.get("tmdbid") or transfer_item.get("tmdbid") or 0)
    season = int(cloud_item.get("season") or transfer_item.get("season") or 0)
    expected_count = int(cloud_item.get("expected_count") or transfer_item.get("expected_count") or 0)
    size_bytes = int(cloud_item.get("size_bytes") or transfer_item.get("size_bytes") or 0)
    source_paths = _string_list(transfer_item.get("source_paths")) or _string_list(cloud_item.get("source_paths"))
    source_qb_hashes = _string_list(transfer_item.get("source_qb_hashes")) or _string_list(cloud_item.get("source_qb_hashes"))
    status = str(cloud_item.get("status") or transfer_item.get("source_status") or "")
    raw_recommended = share_item.get("recommended_candidate") if isinstance(share_item.get("recommended_candidate"), dict) else {}
    recommended = dict(raw_recommended) if raw_recommended else {}
    share_candidates = share_item.get("candidates") if isinstance(share_item.get("candidates"), list) else []
    expected_episodes = _int_list(cloud_item.get("expected_episodes")) or _int_list(transfer_item.get("expected_episodes"))
    if recommended:
        recommended["blockers"] = _candidate_diagnostic_blockers(recommended, season, title, expected_episodes)
    candidate_diagnostics = _candidate_diagnostics(share_item, recommended, share_candidates, season, title, expected_episodes)
    strm_root = _strm_root_from_cloud_item(cloud_item, host_strm_root)
    if tmdbid <= 0 and strm_root:
        tmdbid = _tmdbid_from_text(strm_root)
    strm_target_prefix = str(cloud_item.get("strm_target_prefix") or "").rstrip("/")
    cloud_media_path = strm_target_prefix or _cloud_media_path(cloud_root, title, tmdbid, season)
    unrecognized_blockers = _unrecognized_strm_blockers(strm_root, cloud_media_path, strm_target_prefix)

    blockers: List[str] = []
    review_reasons: List[str] = []
    bucket = MANUAL_REVIEW
    next_actions: List[Dict[str, object]] = []

    if status == "cloud_strm_complete":
        if not strm_root:
            review_reasons.append("cloud_complete_but_strm_root_unknown")
        elif unrecognized_blockers:
            review_reasons.extend(unrecognized_blockers)
            blockers.extend(unrecognized_blockers)
        elif cleanup_preview and not _cleanup_preview_ready(cleanup_preview):
            review_reasons.append("cleanup_preview_not_ready")
            blockers.extend(_string_list(cleanup_preview.get("blockers")))
            blockers.extend(_string_list(cleanup_preview.get("execution_blockers")))
        else:
            bucket = AUTO_CLEANUP
            next_actions = _cleanup_validation_commands(
                title=title,
                tmdbid=tmdbid,
                season=season,
                expected_count=expected_count,
                strm_root=strm_root,
                emby_strm_root=_map_strm_root(strm_root, host_strm_root, emby_strm_root),
                source_paths=source_paths,
                env_file=env_file,
                required_target_prefix=strm_target_prefix or required_target_prefix,
                forbidden_target_prefixes=forbidden_target_prefixes,
            )
    elif status == "cloud_strm_not_found":
        candidate_score = int(recommended.get("score") or 0)
        candidate_blockers = _candidate_diagnostic_blockers(recommended, season, title, expected_episodes)
        size_delta = recommended.get("size_delta_ratio")
        if not transfer_item:
            review_reasons.append("missing_transfer_plan_row")
        if not recommended:
            review_reasons.append("no_recommended_mv3_share_candidate")
        if recommended and candidate_score < min_candidate_score:
            review_reasons.append("recommended_candidate_score_below_minimum")
        if recommended and candidate_blockers:
            review_reasons.extend(candidate_blockers)
        if recommended and _candidate_has_explicit_wrong_season(recommended, season):
            review_reasons.append("season_mismatch")
        if recommended:
            review_reasons.extend(_candidate_identity_blockers(title, recommended))
        if recommended and size_delta is None:
            review_reasons.append("remote_size_unknown")
        if isinstance(size_delta, (int, float)) and float(size_delta) > max_auto_size_delta:
            review_reasons.append("remote_size_not_similar_enough")
        if tmdbid <= 0 or season <= 0:
            review_reasons.append("missing_identity")
        if expected_count <= 0:
            review_reasons.append("missing_expected_episode_count")
        if not source_paths:
            review_reasons.append("missing_source_paths")
        if not review_reasons:
            bucket = AUTO_TRANSFER
            next_actions = _transfer_preview_commands(
                title=title,
                tmdbid=tmdbid,
                season=season,
                expected_count=expected_count,
                recommended=recommended,
                source_paths=source_paths,
                env_file=env_file,
                cloud_root=cloud_root,
                mv3_strm_root=mv3_strm_root,
                host_strm_root=host_strm_root,
                required_target_prefix=required_target_prefix,
                forbidden_target_prefixes=forbidden_target_prefixes,
            )
    elif status == "needs_identity_review":
        review_reasons.append("identity_or_season_requires_review")
    else:
        bucket = SKIPPED
        blockers.append(f"unsupported_cloud_status:{status or 'unknown'}")

    if bucket == MANUAL_REVIEW and not review_reasons:
        review_reasons.append("manual_review_required")

    return {
        "bucket": bucket,
        "state": _state_for_bucket(bucket),
        "title": title,
        "tmdbid": tmdbid,
        "season": season,
        "cloud_status": status,
        "size_bytes": size_bytes,
        "size": human_size(size_bytes),
        "expected_episode_count": expected_count,
        "expected_episodes": expected_episodes,
        "source_paths": source_paths,
        "source_qb_hashes": source_qb_hashes,
        "source_titles": _string_list(transfer_item.get("titles")) or _string_list(cloud_item.get("titles")),
        "scan_candidate_count": len(scan_candidates),
        "recommended_candidate": recommended,
        "candidate_count": len(share_candidates),
        "candidate_diagnostics": candidate_diagnostics,
        "search_engines": _string_list(share_item.get("engines")),
        "search_channels": _string_list(share_item.get("channels")),
        "search_drive_type": str(share_item.get("drive_type") or ""),
        "merged_duplicate_count": int(share_item.get("merged_duplicate_count") or 0),
        "cleanup_preview_ready": _cleanup_preview_ready(cleanup_preview) if cleanup_preview else None,
        "cleanup_preview_blockers": _string_list(cleanup_preview.get("blockers")) + _string_list(cleanup_preview.get("execution_blockers")) if cleanup_preview else [],
        "strm_root": strm_root,
        "cloud_media_path": cloud_media_path,
        "strm_target_prefix": strm_target_prefix,
        "review_reasons": sorted(set(review_reasons)),
        "blockers": sorted(set(blockers)),
        "next_actions": next_actions,
    }


def _transfer_preview_commands(
    *,
    title: str,
    tmdbid: int,
    season: int,
    expected_count: int,
    recommended: Dict[str, object],
    source_paths: List[str],
    env_file: str,
    cloud_root: str,
    mv3_strm_root: str,
    host_strm_root: str,
    required_target_prefix: str,
    forbidden_target_prefixes: Sequence[str],
) -> List[Dict[str, object]]:
    keyword = str(recommended.get("search_keyword") or title)
    selection = int(recommended.get("search_index") or 1)
    env = _env_arg(env_file)
    title_contains = title.split(" (", 1)[0].strip() or title
    cloud_media_path = _cloud_media_path(cloud_root, title, tmdbid, season)
    verify_strm_root = host_strm_root or mv3_strm_root
    host_strm_path = _host_strm_path_from_cloud(cloud_media_path, verify_strm_root)
    forbidden_args = " ".join(f'--forbidden-target-prefix "{value}"' for value in forbidden_target_prefixes)
    return [
        {
            "stage": "share_preview",
            "command": (
                f'PYTHONPATH=src python3 -m series_cloud_archiver mv3-share-preview {env}'
                f'--keyword "{keyword}" --selection-index {selection} '
                f"--expected-episode-count {expected_count} --expected-episode-min 1 --expected-episode-max {expected_count} "
                f'--expected-title-contains "{title_contains}" --format json --output <preview-report.json>'
            ),
        },
        {
            "stage": "share_receive_dry_run_only",
            "command": (
                f'PYTHONPATH=src python3 -m series_cloud_archiver mv3-share-receive-one {env}'
                f'--keyword "{keyword}" --selection-index {selection} --receive-selected-folder '
                f"--verified-folder-browse-report <preview-report.json> "
                f"--expected-episode-count {expected_count} --expected-episode-min 1 --expected-episode-max {expected_count} "
                f'--expected-title-contains "{title_contains}" --target-path "/未整理" '
                f"--format json --output <receive-report.json>"
            ),
        },
        {
            "stage": "organize_generate_strm_dry_run_gate",
            "command": (
                f'PYTHONPATH=src python3 -m series_cloud_archiver mv3-organize-transfer-from-browse {env}'
                f"--browse-report <cloud-browse-report.json> --target-dir /已整理 --strm-dir {mv3_strm_root} "
                f"--tmdb-id {tmdbid} --expected-episode-count {expected_count} "
                f"--expected-episode-min 1 --expected-episode-max {expected_count} "
                f"--format json --output <organize-report.json>"
            ),
        },
        {
            "stage": "strm_verify",
            "command": (
                f'PYTHONPATH=src python3 -m series_cloud_archiver strm-verify --title "{title}" '
                f'--strm-root "{host_strm_path}" --expected-episode-count {expected_count} '
                f"--expected-episode-min 1 --expected-episode-max {expected_count} "
                f'--required-target-prefix "{required_target_prefix}" {forbidden_args} '
                f"--format json --output <strm-verify.json>"
            ),
        },
        {
            "stage": "cleanup_preview_after_all_green",
            "command": (
                f'PYTHONPATH=src python3 -m series_cloud_archiver mp-cleanup-preview {env}'
                f'--title "{title_contains}" --expected-tmdbid {tmdbid} --expected-season {season} '
                f"--format json --output <mp-cleanup-preview.json>"
            ),
            "source_paths": source_paths,
        },
    ]


def _cleanup_validation_commands(
    *,
    title: str,
    tmdbid: int,
    season: int,
    expected_count: int,
    strm_root: str,
    emby_strm_root: str,
    source_paths: List[str],
    env_file: str,
    required_target_prefix: str,
    forbidden_target_prefixes: Sequence[str],
) -> List[Dict[str, object]]:
    env = _env_arg(env_file)
    forbidden_args = " ".join(f'--forbidden-target-prefix "{value}"' for value in forbidden_target_prefixes)
    title_contains = title.split(" (", 1)[0].strip() or title
    emby_root = emby_strm_root or strm_root
    return [
        {
            "stage": "strm_verify",
            "command": (
                f'PYTHONPATH=src python3 -m series_cloud_archiver strm-verify --title "{title}" '
                f'--strm-root "{strm_root}" --expected-episode-count {expected_count} '
                f"--expected-episode-min 1 --expected-episode-max {expected_count} "
                f'--required-target-prefix "{required_target_prefix}" {forbidden_args} '
                f"--format json --output <strm-verify.json>"
            ),
        },
        {
            "stage": "strm_nfo_language_audit",
            "command": (
                f'PYTHONPATH=src python3 -m series_cloud_archiver strm-nfo-language-audit '
                f'--strm-root "{strm_root}" --expected-nfo-count {expected_count} '
                f'--format json --output <nfo-language-audit.json>'
            ),
        },
        {
            "stage": "emby_local_update_verify",
            "command": (
                f'PYTHONPATH=src python3 -m series_cloud_archiver emby-media-updated {env}'
                f'--title "{title}" --updated-path "{emby_root}" --strm-path-prefix "{emby_root}" '
                f"--expected-strm-records {expected_count + 1} "
                f"--expected-episode-count {expected_count} --expected-episode-min 1 --expected-episode-max {expected_count} "
                f"--format json --output <emby-verify.json>"
            ),
        },
        {
            "stage": "cleanup_preview_after_all_green",
            "command": (
                f'PYTHONPATH=src python3 -m series_cloud_archiver mp-cleanup-preview {env}'
                f'--title "{title_contains}" --expected-tmdbid {tmdbid} --expected-season {season} '
                f"--format json --output <mp-cleanup-preview.json>"
            ),
            "source_paths": source_paths,
        },
    ]


def _finalize_plan_row(
    index: int,
    item: Dict[str, object],
    *,
    env_file: str,
    cloud_root: str,
    host_strm_root: str,
    mp_strm_root: str,
    service_strm_root: str,
    required_target_prefix: str,
    forbidden_target_prefixes: Sequence[str],
    embedded_subtitle_policy: str = "auto",
) -> Dict[str, object]:
    title = str(item.get("title") or "")
    tmdbid = int(item.get("tmdbid") or 0)
    season = int(item.get("season") or 0)
    expected_count = int(item.get("expected_episode_count") or item.get("expected_count") or 0)
    expected_episodes = _int_list(item.get("expected_episodes"))
    source_paths = _string_list(item.get("source_paths"))
    source_qb_hashes = _string_list(item.get("source_qb_hashes"))
    hlink_root = _first_hlink_path(source_paths)
    cloud_season_path = str(item.get("cloud_media_path") or "")
    planned_cloud_title_path = _cloud_title_path_from_item(item, cloud_root)
    strm_root = str(item.get("strm_root") or "") or _host_strm_path_from_cloud_title(planned_cloud_title_path, host_strm_root)
    actual_required_prefix = str(item.get("strm_target_prefix") or "").rstrip("/")
    detected_required_prefix = _detect_single_strm_target_prefix(strm_root)
    if not actual_required_prefix and detected_required_prefix:
        actual_required_prefix = detected_required_prefix
    derived_cloud_season_path = _cloud_target_prefix_from_strm_root(strm_root)
    cloud_title_path = _cloud_title_path_from_cloud_path(actual_required_prefix) or _cloud_title_path_from_strm_root(strm_root) or planned_cloud_title_path
    cloud_required_prefix = required_target_prefix or actual_required_prefix or derived_cloud_season_path or cloud_season_path or cloud_title_path
    mp_root = _map_strm_root(strm_root, host_strm_root, mp_strm_root) if mp_strm_root else _map_strm_root(strm_root, host_strm_root, service_strm_root)
    service_root = _map_strm_root(strm_root, host_strm_root, service_strm_root)
    unrecognized_blockers = _unrecognized_strm_blockers(strm_root, cloud_season_path, actual_required_prefix)

    blockers: List[str] = []
    skip_reasons: List[str] = []
    if not title:
        blockers.append("title_required")
    if tmdbid <= 0:
        blockers.append("tmdb_id_required")
    if season <= 0:
        blockers.append("season_required")
    if expected_count <= 0:
        blockers.append("expected_episode_count_required")
    if not hlink_root:
        blockers.append("hlink_root_required")
    if not strm_root:
        blockers.append("strm_root_required")
    if not mp_root:
        blockers.append("mp_strm_root_required")
    if not service_root:
        blockers.append("service_strm_root_required")
    if not cloud_title_path:
        blockers.append("cloud_title_path_required")
    bucket = str(item.get("bucket") or "")
    if bucket != AUTO_CLEANUP:
        skip_reasons.append(f"not_ready_for_finalize:{bucket or 'unknown'}")
    if bucket not in {AUTO_CLEANUP, MANUAL_REVIEW, AUTO_TRANSFER}:
        skip_reasons.append("unsupported_batch_bucket")
    blockers.extend(unrecognized_blockers)

    status = "planned_finalize" if not blockers and not skip_reasons else "skipped_finalize"
    command_context = {
        "report_prefix": _report_prefix(title, tmdbid, season),
        "env_file": env_file,
        "title_contains": title.split(" (", 1)[0].strip() or title,
        "embedded_subtitle_policy": _normalize_embedded_subtitle_policy(embedded_subtitle_policy),
    }
    commands = (
        _finalize_commands(
            title=title,
            tmdbid=tmdbid,
            season=season,
            expected_count=expected_count,
            expected_episodes=expected_episodes,
            hlink_root=hlink_root,
            strm_root=strm_root,
            mp_root=mp_root,
            service_root=service_root,
            cloud_title_path=cloud_title_path,
            cloud_required_prefix=cloud_required_prefix,
            forbidden_target_prefixes=forbidden_target_prefixes,
            env_file=env_file,
            embedded_subtitle_policy=str(command_context["embedded_subtitle_policy"]),
            report_prefix=str(command_context["report_prefix"]),
        )
        if status == "planned_finalize"
        else []
    )

    return {
        "source_index": index,
        "status": status,
        "title": title,
        "tmdbid": tmdbid,
        "season": season,
        "expected_episode_count": expected_count,
        "expected_episodes": expected_episodes,
        "source_paths": source_paths,
        "source_qb_hashes": source_qb_hashes,
        "hlink_root": hlink_root,
        "strm_root": strm_root,
        "mp_strm_root": mp_root,
        "service_strm_root": service_root,
        "cloud_title_path": cloud_title_path,
        "cloud_media_path": cloud_season_path,
        "strm_target_prefix": actual_required_prefix,
        "required_target_prefix": cloud_required_prefix,
        "forbidden_target_prefixes": list(forbidden_target_prefixes),
        "embedded_subtitle_policy": str(command_context["embedded_subtitle_policy"]),
        "commands": commands,
        "command_context": command_context,
        "skip_reasons": sorted(set(skip_reasons)),
        "blockers": sorted(set(blockers)),
        "approval_required_after_gates": "--approve-delete",
        "safety": "plan row only; commands must be run in order, and cleanup execute still requires an explicit approval flag not included here",
    }


def _finalize_commands(
    *,
    title: str,
    tmdbid: int,
    season: int,
    expected_count: int,
    expected_episodes: Sequence[int],
    hlink_root: str,
    strm_root: str,
    mp_root: str,
    service_root: str,
    cloud_title_path: str,
    cloud_required_prefix: str,
    forbidden_target_prefixes: Sequence[str],
    env_file: str,
    embedded_subtitle_policy: str = "auto",
    report_prefix: str,
) -> List[Dict[str, object]]:
    env = _env_arg_q(env_file)
    title_q = _q(title)
    title_contains_q = _q(title.split(" (", 1)[0].strip() or title)
    strm_q = _q(strm_root)
    mp_q = _q(mp_root)
    service_q = _q(service_root)
    emby_updated_args = " ".join(f"--updated-path {_q(path)}" for path in _emby_media_updated_paths(service_root))
    hlink_q = _q(hlink_root)
    cloud_title_q = _q(cloud_title_path)
    required_q = _q(cloud_required_prefix)
    forbidden_args = " ".join(f"--forbidden-target-prefix {_q(value)}" for value in forbidden_target_prefixes)
    embedded_policy = _normalize_embedded_subtitle_policy(embedded_subtitle_policy)
    preview_report = f"{report_prefix}-cleanup-preview.json"
    expected_hash_placeholder = "<full-qb-hash-from-cleanup-preview>"
    normalized_expected_episodes = sorted({int(episode) for episode in expected_episodes if int(episode) > 0})
    expected_episode_min = min(normalized_expected_episodes) if normalized_expected_episodes else 1
    expected_episode_max = max(normalized_expected_episodes) if normalized_expected_episodes else expected_count
    return [
        {
            "stage": "strm_verify",
            "output": f"{report_prefix}-strm-verify.json",
            "command": (
                f"PYTHONPATH=src python3 -m series_cloud_archiver strm-verify --title {title_q} "
                f"--strm-root {strm_q} --expected-episode-count {expected_count} "
                f"--expected-episode-min {expected_episode_min} --expected-episode-max {expected_episode_max} "
                f"--required-target-prefix {required_q} {forbidden_args} "
                f"--format json --output {report_prefix}-strm-verify.json"
            ),
        },
        {
            "stage": "strm_embedded_subtitle_audit",
            "output": f"{report_prefix}-embedded-subtitle.json",
            "command": (
                f"PYTHONPATH=src python3 -m series_cloud_archiver strm-embedded-subtitle-audit "
                f"--strm-root {strm_q} --expected-episode-count {expected_count} "
                f"--embedded-subtitle-policy {embedded_policy} --format json --output {report_prefix}-embedded-subtitle.json"
            ),
        },
        {
            "stage": "mp_scrape_strm",
            "output": f"{report_prefix}-mp-scrape.json",
            "command": (
                f"PYTHONPATH=src python3 -m series_cloud_archiver mp-scrape-strm {env}"
                f"--strm-path {strm_q} --mp-path {mp_q} --storage local --type dir "
                f"--approve-scrape --format json --output {report_prefix}-mp-scrape.json"
            ),
        },
        {
            "stage": "strm_nfo_language_audit",
            "output": f"{report_prefix}-nfo-language.json",
            "command": (
                f"PYTHONPATH=src python3 -m series_cloud_archiver strm-nfo-language-audit "
                f"--strm-root {strm_q} --expected-nfo-count {expected_count} "
                f"--format json --output {report_prefix}-nfo-language.json"
            ),
        },
        {
            "stage": "emby_media_updated_verify",
            "output": f"{report_prefix}-emby-media-updated.json",
            "command": (
                f"PYTHONPATH=src python3 -m series_cloud_archiver emby-media-updated {env}"
                f"--title {title_q} {emby_updated_args} --update-type Created "
                f"--strm-path-prefix {service_q} --expected-episode-count {expected_count} "
                f"--expected-episode-min {expected_episode_min} --expected-episode-max {expected_episode_max} "
                f"--verify-poll-seconds 3 --verify-max-wait-seconds 45 "
                f"--format json --output {report_prefix}-emby-media-updated.json"
            ),
        },
        {
            "stage": "cloud_hlink_cleanup_preview",
            "output": preview_report,
            "command": (
                f"PYTHONPATH=src python3 -m series_cloud_archiver cloud-hlink-cleanup-preview {env}"
                f"--title {title_contains_q} --expected-tmdbid {tmdbid} --hlink-root {hlink_q} "
                f"--strm-root {strm_q} --expected-episode-count {expected_count} "
                f"--expected-episode-min {expected_episode_min} --expected-episode-max {expected_episode_max} "
                f"--required-target-prefix {required_q} {forbidden_args} "
                f"--cloud-media-path {cloud_title_q} --cloud-media-storage 115-default "
                f"--format json --output {preview_report}"
            ),
        },
        {
            "stage": "cloud_hlink_cleanup_execute_approval_required",
            "requires": [preview_report, "cleanup preview ready_for_execute=true", "human approval"],
            "approval_flag_required": "--approve-delete",
            "command": (
                f"PYTHONPATH=src python3 -m series_cloud_archiver cloud-hlink-cleanup-execute {env}"
                f"--preview-report {preview_report} --expected-title {title_contains_q} "
                f"--expected-tmdbid {tmdbid} --expected-hlink-root {hlink_q} "
                f"--expected-qb-hash {expected_hash_placeholder} "
                f"--format json --output {report_prefix}-cleanup-execute.json "
                "# approval required before execution"
            ),
        },
    ]


def _items_by_identity(raw_items: object) -> Dict[Tuple[int, int], Dict[str, object]]:
    result: Dict[Tuple[int, int], Dict[str, object]] = {}
    if not isinstance(raw_items, list):
        return result
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        key = _identity_key(item)
        if key != (0, 0):
            result[key] = item
    return result


def _cleanup_previews_by_identity(raw_items: Sequence[Dict[str, object]]) -> Dict[Tuple[int, int], Dict[str, object]]:
    result: Dict[Tuple[int, int], Dict[str, object]] = {}
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        tmdbid = int(item.get("expected_tmdbid") or item.get("tmdbid") or 0)
        season = int(item.get("expected_season") or item.get("season") or 0)
        key = (tmdbid, season)
        if key == (0, 0):
            continue
        existing = result.get(key)
        if existing is None or _cleanup_preview_rank(item) > _cleanup_preview_rank(existing):
            result[key] = item
    return result


def _cleanup_preview_rank(item: Dict[str, object]) -> Tuple[int, int]:
    return (
        1 if _cleanup_preview_ready(item) else 0,
        int((item.get("summary") or {}).get("records_matched") or 0) if isinstance(item.get("summary"), dict) else 0,
    )


def _cleanup_preview_ready(item: Dict[str, object]) -> bool:
    if not item:
        return False
    if item.get("ready_for_execute") is not None:
        return bool(item.get("ready_for_execute"))
    return bool(item.get("ready_for_manual_cleanup_approval") or item.get("ok"))


def _candidate_has_explicit_wrong_season(candidate: Dict[str, object], expected_season: int) -> bool:
    if expected_season <= 0:
        return False
    text = " ".join(
        str(candidate.get(key) or "")
        for key in ("title", "name")
        if str(candidate.get(key) or "")
    )
    seasons = _explicit_seasons_from_text(text)
    return bool(seasons and expected_season not in seasons)


def _candidate_identity_blockers(expected_title: str, candidate: Dict[str, object]) -> List[str]:
    remote_title = str(candidate.get("title") or candidate.get("name") or "")
    if _candidate_has_chinese_subtitle_drift(expected_title, remote_title):
        return ["possible_chinese_subtitle_mismatch"]
    return []


def _candidate_has_chinese_subtitle_drift(expected_title: str, remote_title: str) -> bool:
    expected = _first_chinese_run(_strip_identity_suffix(expected_title))
    if len(expected) < 2:
        return False
    remote = re.sub(r"\s+", "", remote_title or "")
    index = remote.find(expected)
    if index < 0:
        return False
    suffix = _candidate_title_suffix(remote[index + len(expected) :])
    if not suffix or _candidate_suffix_is_metadata(suffix):
        return False
    return bool(re.match(r"(?:\d{1,4}[\s:：\-—_]*[\u4e00-\u9fff]|[\u4e00-\u9fff]{1,12})", suffix))


def _candidate_title_suffix(value: str) -> str:
    text = re.sub(r"^[\s:：,，\-—_【】\[\]（）()]+", "", value or "")
    text = re.sub(r"^(?:19|20)\d{2}[)）]?", "", text)
    return re.sub(r"^[\s:：,，\-—_【】\[\]（）()]+", "", text)


def _candidate_suffix_is_metadata(value: str) -> bool:
    return bool(
        re.match(
            r"(?i)^(?:"
            r"S0?\d{1,2}(?:E|\b)|Season0?\d{1,2}\b|第?\d{1,3}[集话話期]|第\d{1,2}季|"
            r"第[一二三四五六七八九十百两]+[季集部]|[全共]\d{1,3}[集话話期]|"
            r"更新|更至|完结|全集|Complete|4K|8K|720P|1080P|2160P|HDR|DV|DOVI|WEB|"
            r"BluRay|BD|Remux|HEVC|H265|H264|杜比|高码|国粤|国语|粤语|中字"
            r")",
            value or "",
        )
    )


def _first_chinese_run(value: str) -> str:
    match = re.search(r"[\u4e00-\u9fff]{2,}", value or "")
    return match.group(0) if match else ""


def _candidate_diagnostics(
    share_item: Dict[str, object],
    recommended: Dict[str, object],
    candidates: List[object],
    expected_season: int,
    expected_title: str,
    expected_episodes: Sequence[int],
) -> Dict[str, object]:
    candidate_rows = [candidate for candidate in candidates if isinstance(candidate, dict)]
    best = _best_candidate_for_diagnostics(recommended, candidate_rows)
    blocker_counts: Counter = Counter()
    reason_counts: Counter = Counter()
    for candidate in candidate_rows:
        blocker_counts.update(_candidate_diagnostic_blockers(candidate, expected_season, expected_title, expected_episodes))
        reason_counts.update(_string_list(candidate.get("reasons")))

    return {
        "search_ok": bool(share_item.get("search_ok")) if share_item else False,
        "search_result_count": int(share_item.get("search_result_count") or 0) if share_item else 0,
        "search_warnings": _string_list(share_item.get("warnings")) if share_item else [],
        "recommended_candidate_present": bool(recommended),
        "best_candidate": _candidate_diagnostic_summary(best, expected_season, expected_title, expected_episodes) if best else {},
        "candidate_score_max": int(best.get("score") or 0) if best else 0,
        "candidate_blocker_counts": dict(sorted(blocker_counts.items())),
        "candidate_reason_counts": dict(sorted(reason_counts.items())),
        "top_candidates": [
            _candidate_diagnostic_summary(candidate, expected_season, expected_title, expected_episodes)
            for candidate in candidate_rows[:3]
        ],
    }


def _best_candidate_for_diagnostics(recommended: Dict[str, object], candidates: List[Dict[str, object]]) -> Dict[str, object]:
    if recommended:
        return recommended
    if not candidates:
        return {}
    return sorted(candidates, key=_candidate_diagnostic_rank, reverse=True)[0]


def _candidate_diagnostic_rank(candidate: Dict[str, object]) -> Tuple[int, int, float, int]:
    blockers = _string_list(candidate.get("blockers"))
    size_delta = candidate.get("size_delta_ratio")
    size_fit = 1.0 - float(size_delta) if isinstance(size_delta, (int, float)) else -1.0
    return (
        int(candidate.get("score") or 0),
        -len(blockers),
        size_fit,
        -int(candidate.get("search_index") or 0),
    )


def _candidate_diagnostic_summary(
    candidate: Dict[str, object],
    expected_season: int,
    expected_title: str,
    expected_episodes: Sequence[int],
) -> Dict[str, object]:
    blockers = _candidate_diagnostic_blockers(candidate, expected_season, expected_title, expected_episodes)
    return {
        "search_index": int(candidate.get("search_index") or 0),
        "search_keyword": str(candidate.get("search_keyword") or ""),
        "title": str(candidate.get("title") or ""),
        "channel": str(candidate.get("channel") or ""),
        "source_label": str(candidate.get("source_label") or ""),
        "drive_type": str(candidate.get("drive_type") or ""),
        "engines": _string_list(candidate.get("engines")),
        "search_channels": _string_list(candidate.get("search_channels")),
        "needs_resolve": bool(candidate.get("needs_resolve")),
        "score": int(candidate.get("score") or 0),
        "size": str(candidate.get("size") or ""),
        "size_bytes": int(candidate.get("size_bytes") or 0),
        "size_delta_ratio": candidate.get("size_delta_ratio"),
        "reasons": _string_list(candidate.get("reasons")),
        "blockers": blockers,
    }


def _candidate_diagnostic_blockers(
    candidate: Dict[str, object],
    expected_season: int,
    expected_title: str,
    expected_episodes: Sequence[int] = (),
) -> List[str]:
    blockers = _string_list(candidate.get("blockers"))
    if _candidate_has_explicit_wrong_season(candidate, expected_season) and "season_mismatch" not in blockers:
        blockers.append("season_mismatch")
    for blocker in _candidate_identity_blockers(expected_title, candidate):
        if blocker not in blockers:
            blockers.append(blocker)
    for blocker in _candidate_episode_blockers(candidate, expected_episodes):
        if blocker not in blockers:
            blockers.append(blocker)
    return blockers


def _candidate_episode_blockers(candidate: Dict[str, object], expected_episodes: Sequence[int]) -> List[str]:
    expected = sorted({int(item) for item in expected_episodes if int(item) > 0})
    episodes = _int_list(candidate.get("episode_numbers"))
    if not expected or not episodes:
        return []
    blockers: List[str] = []
    if [episode for episode in expected if episode not in episodes]:
        blockers.append("missing_expected_episodes")
    if [episode for episode in episodes if episode not in expected]:
        blockers.append("unexpected_episodes")
    return blockers


def _explicit_seasons_from_text(text: str) -> List[int]:
    seasons = set()
    for pattern in (
        r"(?i)\bS0?(\d{1,2})(?=E|\b)",
        r"(?i)\bSeason\s*0?(\d{1,2})\b",
        r"第\s*0?(\d{1,2})\s*季",
    ):
        for value in re.findall(pattern, text or ""):
            season = int(value)
            if 0 < season <= 99:
                seasons.add(season)
    return sorted(seasons)


def _share_plan_item_rank(item: Dict[str, object]) -> Tuple[int, int, int, float]:
    candidate = item.get("recommended_candidate") if isinstance(item.get("recommended_candidate"), dict) else {}
    blockers = _string_list(candidate.get("blockers")) if candidate else []
    size_delta = candidate.get("size_delta_ratio") if candidate else None
    size_fit = 1.0 - float(size_delta) if isinstance(size_delta, (int, float)) else -1.0
    return (
        1 if candidate else 0,
        1 if candidate and not blockers else 0,
        int(candidate.get("score") or 0) if candidate else 0,
        size_fit,
    )


def _scan_candidates_by_identity(raw_items: object) -> Dict[Tuple[int, int], List[Dict[str, object]]]:
    result: Dict[Tuple[int, int], List[Dict[str, object]]] = {}
    if not isinstance(raw_items, list):
        return result
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        tmdbid, season = _scan_identity(item)
        if tmdbid and season:
            result.setdefault((tmdbid, season), []).append(item)
    return result


def _scan_identity(item: Dict[str, object]) -> Tuple[int, int]:
    for source_key in ("manual_completion", "mp"):
        source = item.get(source_key)
        if isinstance(source, dict):
            tmdbid = int(source.get("tmdbid") or 0)
            season = int(source.get("season") or 0)
            if tmdbid and season:
                return tmdbid, season
    tmdbid = _tmdbid_from_text(str(item.get("title") or "") + " " + str(item.get("path") or ""))
    seasons = item.get("seasons")
    season = int(seasons[0]) if isinstance(seasons, list) and len(seasons) == 1 and str(seasons[0]).isdigit() else 0
    return tmdbid, season


def _identity_key(item: Dict[str, object]) -> Tuple[int, int]:
    return int(item.get("tmdbid") or 0), int(item.get("season") or 0)


def _state_for_bucket(bucket: str) -> str:
    return {
        AUTO_TRANSFER: "planned_share_preview_then_transfer",
        AUTO_CLEANUP: "planned_validation_then_cleanup",
        MANUAL_REVIEW: "held_for_manual_review",
        SKIPPED: "skipped",
    }.get(bucket, "unknown")


def _batch_sort_key(row: Dict[str, object]) -> Tuple[int, int, str]:
    rank = {AUTO_CLEANUP: 0, AUTO_TRANSFER: 1, MANUAL_REVIEW: 2, MANUAL_EXCLUSION: 3, SKIPPED: 4}.get(str(row.get("bucket") or ""), 9)
    return rank, -int(row.get("size_bytes") or 0), str(row.get("title") or "")


def _batch_warnings(
    cloud_report: Dict[str, object],
    transfer_plan: Optional[Dict[str, object]],
    share_search_plan: Optional[Dict[str, object]],
) -> List[str]:
    warnings: List[str] = []
    for report in (cloud_report, transfer_plan or {}, share_search_plan or {}):
        raw = report.get("warnings") if isinstance(report, dict) else []
        if isinstance(raw, list):
            warnings.extend(str(item) for item in raw if str(item))
    if not transfer_plan:
        warnings.append("transfer_plan_missing_or_generated_without_saved_report")
    if not share_search_plan:
        warnings.append("share_search_plan_missing_auto_transfer_will_require_search")
    return sorted(set(warnings))


def _strm_root_from_cloud_item(item: Dict[str, object], host_strm_root: str) -> str:
    samples = _string_list(item.get("strm_paths_sample"))
    if not samples:
        return ""
    path = samples[0]
    if path.lower().endswith(".strm"):
        root = str(PurePosixPath(path).parent)
    else:
        root = path
    if host_strm_root and root.startswith("/strm/"):
        return host_strm_root.rstrip("/") + root[len("/strm") :]
    return root


def _cloud_media_path(cloud_root: str, title: str, tmdbid: int, season: int) -> str:
    root = (cloud_root or DEFAULT_CLOUD_ROOT).rstrip("/")
    clean_title = _strip_identity_suffix(title).strip() or title or "unknown"
    suffix = f" {{tmdbid={tmdbid}}}" if tmdbid else ""
    season_segment = f"Season {season:02d}" if season else "Season XX"
    return f"{root}/{clean_title}{suffix}/{season_segment}"


def _cloud_title_path_from_item(item: Dict[str, object], cloud_root: str) -> str:
    existing = str(item.get("cloud_media_path") or "").rstrip("/")
    for season_pattern in (r"/Season\s*0?\d+$", r"/S0?\d+$", r"/第\s*\d+\s*季$"):
        if re.search(season_pattern, existing, flags=re.IGNORECASE):
            return re.sub(season_pattern, "", existing, flags=re.IGNORECASE)
    title = str(item.get("title") or "")
    tmdbid = int(item.get("tmdbid") or 0)
    root = (cloud_root or DEFAULT_CLOUD_ROOT).rstrip("/")
    clean_title = _strip_identity_suffix(title).strip() or title or "unknown"
    suffix = f" {{tmdbid={tmdbid}}}" if tmdbid else ""
    return f"{root}/{clean_title}{suffix}" if root else ""


def _cloud_target_prefix_from_strm_root(strm_root: str, cloud_root: str = DEFAULT_CLOUD_ROOT) -> str:
    if not strm_root:
        return ""
    normalized = str(strm_root).rstrip("/")
    marker = "/strm/"
    if marker not in normalized:
        return ""
    suffix = normalized.split(marker, 1)[1].strip("/")
    if not suffix:
        return ""
    root_name = PurePosixPath(cloud_root.rstrip("/") or "/").name
    if root_name and suffix == root_name:
        suffix = ""
    elif root_name and suffix.startswith(root_name + "/"):
        suffix = suffix[len(root_name) + 1 :]
    return f"{cloud_root.rstrip('/')}/{suffix}"


def _detect_single_strm_target_prefix(strm_root: str) -> str:
    root = Path(str(strm_root or ""))
    if not strm_root or not root.exists():
        return ""
    prefixes: set[str] = set()
    for path in sorted(root.rglob("*.strm")):
        try:
            content = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        prefix = _season_prefix_from_strm_target(content)
        if prefix:
            prefixes.add(prefix)
        if len(prefixes) > 1:
            return ""
    return next(iter(prefixes)) if len(prefixes) == 1 else ""


def _season_prefix_from_strm_target(content: str) -> str:
    target = _strm_target_path_from_content(content)
    if not target:
        return ""
    match = re.search(r"(?i)^(.+/(?:Season\s*0?\d+|S0?\d+|第\s*\d+\s*季))(?:/.*)?$", target)
    if match:
        return _normalize_cloud_target(match.group(1))
    parent = str(PurePosixPath(target).parent)
    return "" if parent == "." else _normalize_cloud_target(parent)


def _strm_target_path_from_content(content: str) -> str:
    parsed = urllib.parse.urlparse(content)
    if parsed.query:
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        for key in ("path", "file", "target"):
            values = query.get(key)
            if values:
                return _normalize_cloud_target(values[0])
    if parsed.scheme and parsed.netloc:
        return _normalize_cloud_target(urllib.parse.unquote(parsed.path))
    return _normalize_cloud_target(content)


def _unrecognized_strm_blockers(*paths: str) -> List[str]:
    for value in paths:
        if _path_contains_segment(str(value or ""), "未识别"):
            return ["strm_written_to_unrecognized_root"]
    return []


def _path_contains_segment(path: str, segment: str) -> bool:
    if not path or not segment:
        return False
    normalized = str(path).replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    return segment in parts


def _normalize_cloud_target(value: str) -> str:
    text = urllib.parse.unquote(str(value or "")).strip()
    if not text:
        return ""
    text = re.sub(r"\\+", "/", text)
    text = re.sub(r"/+", "/", text)
    return text.rstrip("/")


def _cloud_title_path_from_strm_root(strm_root: str, cloud_root: str = DEFAULT_CLOUD_ROOT) -> str:
    cloud_path = _cloud_target_prefix_from_strm_root(strm_root, cloud_root=cloud_root)
    if not cloud_path:
        return ""
    return _cloud_title_path_from_cloud_path(cloud_path)


def _cloud_title_path_from_cloud_path(cloud_path: str) -> str:
    if not cloud_path:
        return ""
    for season_pattern in (r"/Season\s*0?\d+$", r"/S0?\d+$", r"/第\s*\d+\s*季$"):
        if re.search(season_pattern, cloud_path, flags=re.IGNORECASE):
            return re.sub(season_pattern, "", cloud_path, flags=re.IGNORECASE)
    return str(PurePosixPath(cloud_path).parent)


def _host_strm_path_from_cloud(cloud_media_path: str, mv3_strm_root: str) -> str:
    suffix = cloud_media_path.strip("/")
    for prefix in ("已整理/", "未整理/"):
        if suffix.startswith(prefix):
            suffix = suffix[len(prefix) :]
            break
    return f"{mv3_strm_root.rstrip('/')}/{suffix}"


def _host_strm_path_from_cloud_title(cloud_title_path: str, host_strm_root: str) -> str:
    if not cloud_title_path or not host_strm_root:
        return ""
    suffix = cloud_title_path.strip("/")
    for prefix in ("已整理/", "未整理/"):
        if suffix.startswith(prefix):
            suffix = suffix[len(prefix) :]
            break
    return f"{host_strm_root.rstrip('/')}/{suffix}"


def _map_strm_root(path: str, host_strm_root: str, emby_strm_root: str) -> str:
    if host_strm_root and emby_strm_root:
        left = host_strm_root.rstrip("/")
        if path == left:
            return emby_strm_root.rstrip("/")
        if path.startswith(left + "/"):
            return emby_strm_root.rstrip("/") + path[len(left) :]
    return path


def _review_identity_key(item: Dict[str, object]) -> Tuple[int, int]:
    return int(item.get("tmdbid") or 0), int(item.get("season") or 0)


def _review_preview_by_identity(reports: Sequence[Dict[str, object]]) -> Dict[Tuple[int, int], Dict[str, object]]:
    result: Dict[Tuple[int, int], Dict[str, object]] = {}
    for report_index, report in enumerate(reports, start=1):
        if not isinstance(report, dict):
            continue
        for item in report.get("items", []):
            if not isinstance(item, dict):
                continue
            key = _review_identity_key(item)
            if key == (0, 0):
                continue
            enriched = dict(item)
            enriched["preview_report_index"] = report_index
            existing = result.get(key)
            if existing is None or _review_preview_rank(enriched) > _review_preview_rank(existing):
                result[key] = enriched
    return result


def _review_preview_rank(item: Dict[str, object]) -> Tuple[int, int, int, int]:
    status = str(item.get("status") or "")
    safety_blocked = status == "preview_blocked" and bool(_string_list(item.get("preview_blockers")))
    return (
        4 if safety_blocked else 3 if status == "preview_ready_for_receive" else 2 if status == "preview_blocked" else 1 if _preview_preserves_prior_decision(item) else 0,
        int(item.get("preview_episode_count") or 0),
        int(item.get("candidate_score") or 0),
        -int(item.get("source_index") or 0),
    )


def _preview_preserves_prior_decision(item: Dict[str, object]) -> bool:
    if str(item.get("status") or "") != "skipped_preview":
        return False
    return str(item.get("review_decision") or "") in PRESERVED_PREVIEW_REVIEW_DECISIONS


def _review_transfer_by_identity(reports: Sequence[Dict[str, object]]) -> Dict[Tuple[int, int], Dict[str, object]]:
    result: Dict[Tuple[int, int], Dict[str, object]] = {}
    for report_index, report in enumerate(reports, start=1):
        if not isinstance(report, dict):
            continue
        for item in report.get("items", []):
            if not isinstance(item, dict):
                continue
            key = _review_identity_key(item)
            if key == (0, 0):
                continue
            enriched = dict(item)
            enriched["transfer_report_index"] = report_index
            existing = result.get(key)
            if existing is None or _review_transfer_rank(enriched) > _review_transfer_rank(existing):
                result[key] = enriched
    return result


def _review_transfer_rank(item: Dict[str, object]) -> Tuple[int, int, int, int]:
    status = str(item.get("status") or "")
    status_rank = {
        "organized_requires_finalize": 5,
        "transfer_approval_required": 4,
        "approval_required": 3,
    }.get(status, 2 if status.startswith("failed_") else 1)
    progress = sum(1 for key in ("receive_ok", "browse_ok", "organize_ok", "post_verify_ok") if bool(item.get(key)))
    return status_rank, progress, int(item.get("expected_episode_count") or 0), -int(item.get("transfer_report_index") or 0)


def _review_finalize_by_identity(reports: Sequence[Dict[str, object]]) -> Dict[Tuple[int, int], Dict[str, object]]:
    result: Dict[Tuple[int, int], Dict[str, object]] = {}
    for report_index, report in enumerate(reports, start=1):
        if not isinstance(report, dict):
            continue
        for item in report.get("items", []):
            if not isinstance(item, dict):
                continue
            key = _review_identity_key(item)
            if key == (0, 0):
                continue
            enriched = dict(item)
            enriched["finalize_report_index"] = report_index
            existing = result.get(key)
            if existing is None or _review_finalize_rank(enriched) > _review_finalize_rank(existing):
                result[key] = enriched
    return result


def _review_finalize_rank(item: Dict[str, object]) -> Tuple[int, int, int]:
    status = str(item.get("status") or "")
    status_rank = {
        "already_cleaned_noop": 5,
        "cleanup_executed": 5,
        "cleanup_waiting_for_approval": 4,
        "failed_cleanup_preview": 3,
    }.get(status, 2 if status.startswith("failed_") else 1)
    stages = item.get("stages") if isinstance(item.get("stages"), list) else []
    ok_stages = sum(1 for stage in stages if isinstance(stage, dict) and bool(stage.get("ok")))
    return status_rank, ok_stages, -int(item.get("finalize_report_index") or 0)


def _review_post_cleanup_by_identity(reports: Sequence[Dict[str, object]]) -> Dict[Tuple[int, int], Dict[str, object]]:
    result: Dict[Tuple[int, int], Dict[str, object]] = {}
    for report_index, report in enumerate(reports, start=1):
        if not isinstance(report, dict):
            continue
        for item in _review_post_cleanup_items(report):
            key = _review_identity_key(item)
            if key == (0, 0):
                continue
            enriched = dict(item)
            enriched["post_cleanup_report_index"] = report_index
            existing = result.get(key, {})
            merged = _merge_post_cleanup_items(existing, enriched) if existing else enriched
            if existing and _review_post_cleanup_rank(existing) > _review_post_cleanup_rank(merged):
                merged = existing
            result[key] = merged
    return result


def _review_report_by_identity(report: Dict[str, object]) -> Dict[Tuple[int, int], Dict[str, object]]:
    result: Dict[Tuple[int, int], Dict[str, object]] = {}
    for item in report.get("items", []) if isinstance(report.get("items"), list) else []:
        if not isinstance(item, dict):
            continue
        key = _review_identity_key(item)
        if key == (0, 0):
            continue
        result[key] = item
    return result


def _review_report_by_identity_reports(reports: Sequence[Dict[str, object]]) -> Dict[Tuple[int, int], Dict[str, object]]:
    result: Dict[Tuple[int, int], Dict[str, object]] = {}
    for report_index, report in enumerate(reports, start=1):
        if not isinstance(report, dict):
            continue
        for key, item in _review_report_by_identity(report).items():
            row = dict(item)
            row["prior_review_report_index"] = report_index
            existing = result.get(key)
            if not existing or _prior_review_row_rank(row) >= _prior_review_row_rank(existing):
                result[key] = row
    return result


def _prior_review_row_rank(item: Dict[str, object]) -> Tuple[int, int, int]:
    decision = str(item.get("decision") or "")
    decision_rank = PRIOR_REVIEW_DECISION_RANK.get(decision, 0)
    evidence_rank = _prior_review_evidence_rank(item)
    report_index = int(item.get("prior_review_report_index") or item.get("review_report_index") or 0)
    return decision_rank, evidence_rank, report_index


def _prior_review_evidence_rank(item: Dict[str, object]) -> int:
    evidence_fields = (
        "preview_status",
        "transfer_status",
        "finalize_status",
        "post_cleanup_status",
        "preview_blockers",
        "transfer_blockers",
        "finalize_blockers",
        "post_cleanup_result",
    )
    evidence = sum(1 for field in evidence_fields if str(item.get(field) or ""))
    if str(item.get("preview_status") or "") == "planned_preview":
        evidence -= 1
    return evidence


def _review_post_cleanup_items(report: Dict[str, object]) -> List[Dict[str, object]]:
    if str(report.get("mode") or "") == "cloud-complete-cleanup-execute":
        return [
            _normalize_post_cleanup_item(item)
            for item in _post_cleanup_items_from_cloud_complete_execute(report)
            if isinstance(item, dict)
        ]
    if str(report.get("mode") or "") == "batch-source-orphan-recovery-run":
        return [
            _normalize_post_cleanup_item(item)
            for item in _post_cleanup_items_from_source_orphan_recovery(report)
            if isinstance(item, dict)
        ]
    raw_items = report.get("items")
    if isinstance(raw_items, list):
        return [_normalize_post_cleanup_item(item) for item in raw_items if isinstance(item, dict)]
    evidence = _post_cleanup_gate_item(report)
    if evidence:
        return [_normalize_post_cleanup_item(evidence)]
    return [_normalize_post_cleanup_item(report)]


def _post_cleanup_items_from_source_orphan_recovery(report: Dict[str, object]) -> List[Dict[str, object]]:
    items: List[Dict[str, object]] = []
    for item in report.get("items", []) if isinstance(report.get("items"), list) else []:
        if not isinstance(item, dict):
            continue
        execute_report = _stage_report(item, "source_orphan_multiroot_cleanup_execute")
        if not execute_report:
            execute_report = _stage_report(item, "no_hash_local_absent_noop_verify")
        if not execute_report:
            continue
        if str(execute_report.get("mode") or "") == "no-hash-local-absent-verify":
            gate_item = _post_cleanup_item_from_no_hash_local_absent_verify(execute_report)
            report_label = "batch-source-orphan-recovery-run; no-hash-local-absent-verify"
        else:
            gate_item = _post_cleanup_item_from_source_multiroot_orphan_cleanup_execute(execute_report)
            report_label = "batch-source-orphan-recovery-run; cloud-source-orphan-multiroot-cleanup-execute"
        if not gate_item:
            continue
        gate_item["title"] = item.get("title") or gate_item.get("title", "")
        gate_item["tmdbid"] = int(item.get("tmdbid") or gate_item.get("tmdbid") or 0)
        gate_item["season"] = int(item.get("season") or gate_item.get("season") or 0)
        gate_item["reports"] = report_label
        items.append(gate_item)
    return items


def _post_cleanup_reports_from_finalize_runs(reports: Sequence[Dict[str, object]]) -> List[Dict[str, object]]:
    gate_reports: List[Dict[str, object]] = []
    for report in reports:
        if not isinstance(report, dict):
            continue
        for item in report.get("items", []) if isinstance(report.get("items"), list) else []:
            if not isinstance(item, dict):
                continue
            gate_reports.extend(_post_cleanup_gate_summaries_from_finalize_item(item))
    return gate_reports


def _post_cleanup_gate_summaries_from_finalize_item(item: Dict[str, object]) -> List[Dict[str, object]]:
    stages = item.get("stages") if isinstance(item.get("stages"), list) else []
    if not stages:
        return []
    title = str(item.get("title") or "")
    tmdbid = int(item.get("tmdbid") or 0)
    season = int(item.get("season") or 0)
    episode_count = int(item.get("expected_episode_count") or item.get("episode_count") or 0)
    reports: List[Dict[str, object]] = []
    if _finalize_stage_ok(stages, {"strm_verify"}):
        reports.append(
            {
                "mode": "post-cleanup-gate-summary",
                "source_mode": "batch-finalize-run:strm_verify",
                "title": title,
                "tmdbid": tmdbid,
                "season": season,
                "status": "post_cleanup_gates_partial",
                "strm_ok": "true",
                "episode_count": episode_count,
                "blockers": [],
                "reports": "batch-finalize-run:strm_verify",
            }
        )
    if _finalize_stage_ok(stages, {"strm_nfo_language_audit"}):
        reports.append(
            {
                "mode": "post-cleanup-gate-summary",
                "source_mode": "batch-finalize-run:strm_nfo_language_audit",
                "title": title,
                "tmdbid": tmdbid,
                "season": season,
                "status": "post_cleanup_gates_partial",
                "nfo_ok": "true",
                "blockers": [],
                "reports": "batch-finalize-run:strm_nfo_language_audit",
            }
        )
    if _finalize_stage_ok(stages, {"strm_embedded_subtitle_audit"}):
        embedded_report = _stage_report(item, "strm_embedded_subtitle_audit")
        embedded_item = _post_cleanup_item_from_embedded_subtitle_audit(embedded_report) if embedded_report else {}
        if not embedded_item:
            embedded_item = {
                "mode": "post-cleanup-gate-summary",
                "status": "post_cleanup_gates_partial",
                "embedded_subtitle_ok": "true",
                "embedded_subtitles_required": "true",
                "blockers": [],
            }
        embedded_item["source_mode"] = "batch-finalize-run:strm_embedded_subtitle_audit"
        embedded_item["title"] = title
        embedded_item["tmdbid"] = tmdbid
        embedded_item["season"] = season
        embedded_item["reports"] = "batch-finalize-run:strm_embedded_subtitle_audit"
        reports.append(embedded_item)
    if _finalize_stage_ok(stages, {"emby_media_updated_verify", "emby_media_updated_verify_after_stale_delete"}):
        reports.append(
            {
                "mode": "post-cleanup-gate-summary",
                "source_mode": "batch-finalize-run:emby_media_updated_verify",
                "title": title,
                "tmdbid": tmdbid,
                "season": season,
                "status": "post_cleanup_gates_partial",
                "emby_ok": "true",
                "blockers": [],
                "reports": "batch-finalize-run:emby_media_updated_verify",
            }
        )
    return reports


def _finalize_stage_ok(stages: Sequence[object], wanted: Set[str]) -> bool:
    return any(isinstance(stage, dict) and bool(stage.get("ok")) and str(stage.get("stage") or "") in wanted for stage in stages)


def _post_cleanup_items_from_cloud_complete_execute(report: Dict[str, object]) -> List[Dict[str, object]]:
    items: List[Dict[str, object]] = []
    for result in report.get("results", []) if isinstance(report.get("results"), list) else []:
        if not isinstance(result, dict):
            continue
        verify = result.get("verify") if isinstance(result.get("verify"), dict) else {}
        if verify.get("mode") == "mp-cleanup-verify":
            item = _post_cleanup_item_from_mp_verify(verify)
        else:
            item = {}
        if not item:
            continue
        item["source_mode"] = "cloud-complete-cleanup-execute"
        item["title"] = result.get("title") or item.get("title", "")
        item["tmdbid"] = int(result.get("tmdbid") or item.get("tmdbid") or 0)
        item["season"] = int(result.get("season") or item.get("season") or 0)
        item["blockers"] = sorted(set(_string_list(item.get("blockers")) + _string_list(result.get("blockers"))))
        item["reports"] = "cloud-complete-cleanup-execute; mp-cleanup-verify"
        items.append(item)
    return items


def _post_cleanup_gate_item(report: Dict[str, object]) -> Dict[str, object]:
    mode = str(report.get("mode") or "")
    if mode == "mp-cleanup-verify":
        return _post_cleanup_item_from_mp_verify(report)
    if mode == "strm-nfo-language-audit":
        return _post_cleanup_item_from_nfo_audit(report)
    if mode in {"emby-refresh-verify", "emby-media-updated", "emby-item-refresh-verify"}:
        return _post_cleanup_item_from_emby_verify(report)
    if mode == "strm-verify":
        return _post_cleanup_item_from_strm_verify(report)
    if mode == "strm-embedded-subtitle-audit":
        return _post_cleanup_item_from_embedded_subtitle_audit(report)
    if mode == "cloud-hlink-cleanup-execute":
        return _post_cleanup_item_from_hlink_cleanup_execute(report)
    if mode == "cloud-hlink-orphan-cleanup-execute":
        return _post_cleanup_item_from_hlink_orphan_cleanup_execute(report)
    if mode == "cloud-source-orphan-multiroot-cleanup-execute":
        return _post_cleanup_item_from_source_multiroot_orphan_cleanup_execute(report)
    if mode == "qb-orphan-torrent-cleanup-preview":
        return _post_cleanup_item_from_qb_orphan_preview(report)
    if mode == "no-hash-local-absent-verify":
        return _post_cleanup_item_from_no_hash_local_absent_verify(report)
    if mode == "hlink-empty-root-cleanup":
        return _post_cleanup_item_from_empty_hlink_cleanup(report)
    if mode == "batch-source-orphan-recovery-run":
        return {}
    return {}


def _post_cleanup_item_from_mp_verify(report: Dict[str, object]) -> Dict[str, object]:
    expected = report.get("expected") if isinstance(report.get("expected"), dict) else {}
    filesystem = report.get("filesystem") if isinstance(report.get("filesystem"), dict) else {}
    qb = report.get("qbittorrent") if isinstance(report.get("qbittorrent"), dict) else {}
    mp_history = report.get("mp_transfer_history") if isinstance(report.get("mp_transfer_history"), dict) else {}
    strm = report.get("strm") if isinstance(report.get("strm"), dict) else {}
    combined = strm.get("combined") if isinstance(strm.get("combined"), dict) else {}
    roots = strm.get("roots") if isinstance(strm.get("roots"), list) else []
    identity = _post_cleanup_identity_from_paths(_paths_from_strm_roots(roots))
    source_roots = filesystem.get("source_roots") if isinstance(filesystem.get("source_roots"), list) else []
    destination_roots = filesystem.get("destination_roots") if isinstance(filesystem.get("destination_roots"), list) else []
    episode_count = int(combined.get("episode_count") or expected.get("episode_count") or 0)
    return {
        "mode": "post-cleanup-gate-summary",
        "source_mode": "mp-cleanup-verify",
        "title": report.get("title", ""),
        "tmdbid": int(expected.get("tmdbid") or identity[0] or 0),
        "season": int(expected.get("season") or identity[1] or 0),
        "status": "post_cleanup_gates_partial",
        "qb_remaining": str(int(qb.get("matched_count") or 0)),
        "hlink_exists": _bool_string(any(bool(item.get("exists")) for item in destination_roots if isinstance(item, dict))),
        "source_exists": _bool_string(any(bool(item.get("exists")) for item in source_roots if isinstance(item, dict))),
        "strm_ok": _bool_string(bool(report.get("ok")) and episode_count > 0 and not combined.get("missing_in_range")),
        "mp_history_remaining": str(int(mp_history.get("records_matched") or 0)),
        "episode_count": episode_count,
        "blockers": _string_list(report.get("blockers")),
        "reports": "mp-cleanup-verify",
    }


def _post_cleanup_item_from_strm_verify(report: Dict[str, object]) -> Dict[str, object]:
    expected = report.get("expected") if isinstance(report.get("expected"), dict) else {}
    strm = report.get("strm") if isinstance(report.get("strm"), dict) else {}
    roots = strm.get("roots") if isinstance(strm.get("roots"), list) else []
    combined = strm.get("combined") if isinstance(strm.get("combined"), dict) else {}
    identity = _post_cleanup_identity_from_paths(_paths_from_strm_roots(roots) + [str(expected.get("required_target_prefix") or "")])
    return {
        "mode": "post-cleanup-gate-summary",
        "source_mode": "strm-verify",
        "title": report.get("title", ""),
        "tmdbid": identity[0],
        "season": identity[1],
        "status": "post_cleanup_gates_partial",
        "strm_ok": _bool_string(bool(report.get("ok")) and int(combined.get("episode_count") or 0) > 0 and not combined.get("missing_in_range")),
        "episode_count": int(combined.get("episode_count") or expected.get("episode_count") or 0),
        "blockers": _string_list(report.get("blockers")),
        "reports": "strm-verify",
    }


def _post_cleanup_item_from_embedded_subtitle_audit(report: Dict[str, object]) -> Dict[str, object]:
    expected = report.get("expected") if isinstance(report.get("expected"), dict) else {}
    roots = report.get("roots") if isinstance(report.get("roots"), list) else []
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    identity = _post_cleanup_identity_from_paths(_paths_from_strm_roots(roots))
    strm_file_count = int(summary.get("strm_file_count") or 0)
    ok_count = int(summary.get("files_with_chinese_embedded_subtitle_count") or 0)
    missing_count = int(summary.get("missing_chinese_embedded_subtitle_count") or 0)
    probe_failed_count = int(summary.get("probe_failed_count") or 0)
    subtitles_required = _embedded_subtitles_required_from_report(report)
    return {
        "mode": "post-cleanup-gate-summary",
        "source_mode": "strm-embedded-subtitle-audit",
        "title": report.get("title", ""),
        "tmdbid": identity[0],
        "season": identity[1],
        "status": "post_cleanup_gates_partial",
        "embedded_subtitle_ok": _bool_string(bool(report.get("ok")) and strm_file_count > 0 and (not subtitles_required or (ok_count == strm_file_count and missing_count == 0)) and probe_failed_count == 0),
        "embedded_subtitles_required": _bool_string(subtitles_required),
        "episode_count": int(summary.get("episode_count") or expected.get("expected_episode_count") or 0),
        "blockers": _string_list(report.get("blockers")),
        "reports": "strm-embedded-subtitle-audit",
    }


def _post_cleanup_item_from_nfo_audit(report: Dict[str, object]) -> Dict[str, object]:
    roots = report.get("roots") if isinstance(report.get("roots"), list) else []
    identity = _post_cleanup_identity_from_paths(_paths_from_strm_roots(roots))
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    return {
        "mode": "post-cleanup-gate-summary",
        "source_mode": "strm-nfo-language-audit",
        "tmdbid": identity[0],
        "season": identity[1],
        "status": "post_cleanup_gates_partial",
        "nfo_ok": _bool_string(bool(report.get("ok"))),
        "nfo_count": int(summary.get("nfo_count") or 0),
        "blockers": _string_list(report.get("blockers")),
        "reports": "strm-nfo-language-audit",
    }


def _post_cleanup_item_from_emby_verify(report: Dict[str, object]) -> Dict[str, object]:
    verification = report.get("verification") if isinstance(report.get("verification"), dict) else {}
    strm_paths = verification.get("strm_paths") if isinstance(verification.get("strm_paths"), list) else []
    strm = verification.get("strm") if isinstance(verification.get("strm"), dict) else {}
    identity = _post_cleanup_identity_from_paths([str(item.get("prefix") or "") for item in strm_paths if isinstance(item, dict)])
    totals = verification.get("totals") if isinstance(verification.get("totals"), dict) else {}
    return {
        "mode": "post-cleanup-gate-summary",
        "source_mode": str(report.get("mode") or ""),
        "title": report.get("title", ""),
        "tmdbid": identity[0],
        "season": identity[1],
        "status": "post_cleanup_gates_partial",
        "emby_ok": _bool_string(bool(report.get("ok")) and int(totals.get("stale_records") or 0) == 0 and int(strm.get("episode_count") or 0) > 0 and not strm.get("missing_in_range")),
        "emby_records": int(totals.get("strm_records") or 0),
        "episode_count": int(strm.get("episode_count") or 0),
        "blockers": _string_list(report.get("blockers")) + _string_list(verification.get("blockers")),
        "reports": str(report.get("mode") or ""),
    }


def _post_cleanup_item_from_qb_orphan_preview(report: Dict[str, object]) -> Dict[str, object]:
    expected = report.get("expected") if isinstance(report.get("expected"), dict) else {}
    filesystem = report.get("filesystem") if isinstance(report.get("filesystem"), dict) else {}
    qb = report.get("qbittorrent") if isinstance(report.get("qbittorrent"), dict) else {}
    mp_history = report.get("moviepilot") if isinstance(report.get("moviepilot"), dict) else {}
    strm = report.get("strm") if isinstance(report.get("strm"), dict) else {}
    strm_section = strm.get("strm") if isinstance(strm.get("strm"), dict) else {}
    combined = strm_section.get("combined") if isinstance(strm_section.get("combined"), dict) else {}
    roots = strm_section.get("roots") if isinstance(strm_section.get("roots"), list) else []
    identity = _post_cleanup_identity_from_paths(_paths_from_strm_roots(roots) + [str(expected.get("required_target_prefix") or "")])
    source_roots = filesystem.get("source_roots") if isinstance(filesystem.get("source_roots"), list) else []
    hlink_roots = filesystem.get("hlink_roots") if isinstance(filesystem.get("hlink_roots"), list) else []
    qb_remaining = int(qb.get("matched_count") or 0)
    missing_hashes = qb.get("missing_hashes") if isinstance(qb.get("missing_hashes"), list) else []
    expected_hashes = expected.get("qb_hashes") if isinstance(expected.get("qb_hashes"), list) else []
    qbit_absent = qb_remaining == 0 and sorted(str(item) for item in missing_hashes) == sorted(str(item) for item in expected_hashes)
    return {
        "mode": "post-cleanup-gate-summary",
        "source_mode": "qb-orphan-torrent-cleanup-preview",
        "title": report.get("title", ""),
        "tmdbid": int(expected.get("tmdbid") or identity[0] or 0),
        "season": int(identity[1] or 0),
        "status": "post_cleanup_gates_partial",
        "qb_remaining": "0" if qbit_absent else str(qb_remaining),
        "hlink_exists": _bool_string(any(bool(item.get("exists")) for item in hlink_roots if isinstance(item, dict))),
        "source_exists": _bool_string(any(bool(item.get("exists")) for item in source_roots if isinstance(item, dict))),
        "strm_ok": _bool_string(bool(strm.get("ok")) and int(combined.get("episode_count") or 0) > 0 and not combined.get("missing_in_range")),
        "mp_history_remaining": str(int(mp_history.get("matched_count") or 0)),
        "episode_count": int(combined.get("episode_count") or expected.get("episode_count") or 0),
        "blockers": [blocker for blocker in _string_list(report.get("blockers")) if blocker != "qb_torrent_not_found"],
        "reports": "qb-orphan-torrent-cleanup-preview",
    }


def _post_cleanup_item_from_hlink_cleanup_execute(report: Dict[str, object]) -> Dict[str, object]:
    verification = report.get("verification") if isinstance(report.get("verification"), dict) else {}
    strm_report = verification.get("strm") if isinstance(verification.get("strm"), dict) else {}
    expected = strm_report.get("expected") if isinstance(strm_report.get("expected"), dict) else {}
    strm_section = strm_report.get("strm") if isinstance(strm_report.get("strm"), dict) else {}
    combined = strm_section.get("combined") if isinstance(strm_section.get("combined"), dict) else {}
    roots = strm_section.get("roots") if isinstance(strm_section.get("roots"), list) else []
    hlink_delete = report.get("hlink_delete") if isinstance(report.get("hlink_delete"), dict) else {}
    identity = _post_cleanup_identity_from_paths(
        _paths_from_strm_roots(roots)
        + [
            str(expected.get("required_target_prefix") or ""),
            str(hlink_delete.get("path") or ""),
            str(report.get("title") or ""),
        ]
    )
    source_roots = verification.get("source_roots") if isinstance(verification.get("source_roots"), list) else []
    qb_remaining = verification.get("qb_remaining") if isinstance(verification.get("qb_remaining"), list) else []
    source_exists = ""
    if source_roots:
        source_exists = _bool_string(any(bool(item.get("exists")) for item in source_roots if isinstance(item, dict)))
    return {
        "mode": "post-cleanup-gate-summary",
        "source_mode": "cloud-hlink-cleanup-execute",
        "title": report.get("title", ""),
        "tmdbid": int(identity[0] or 0),
        "season": int(identity[1] or 0),
        "status": "post_cleanup_gates_partial",
        "qb_remaining": "0" if bool(report.get("ok")) and not qb_remaining else str(len(qb_remaining)),
        "hlink_exists": _bool_string(not bool(report.get("ok")) or bool(verification.get("hlink_exists")) or not bool(hlink_delete.get("ok"))),
        "source_exists": source_exists,
        "strm_ok": _bool_string(bool(report.get("ok")) and bool(strm_report.get("ok")) and int(combined.get("episode_count") or 0) > 0 and not combined.get("missing_in_range")),
        "episode_count": int(combined.get("episode_count") or expected.get("episode_count") or 0),
        "blockers": sorted(set(_string_list(report.get("blockers")) + _string_list(verification.get("blockers")))),
        "reports": "cloud-hlink-cleanup-execute",
    }


def _post_cleanup_item_from_hlink_orphan_cleanup_execute(report: Dict[str, object]) -> Dict[str, object]:
    current_precheck = report.get("current_precheck") if isinstance(report.get("current_precheck"), dict) else {}
    verification = report.get("verification") if isinstance(report.get("verification"), dict) else {}
    expected = current_precheck.get("expected") if isinstance(current_precheck.get("expected"), dict) else {}
    strm_report = verification.get("strm") if isinstance(verification.get("strm"), dict) else current_precheck.get("strm") if isinstance(current_precheck.get("strm"), dict) else {}
    strm_section = strm_report.get("strm") if isinstance(strm_report.get("strm"), dict) else {}
    combined = strm_section.get("combined") if isinstance(strm_section.get("combined"), dict) else {}
    roots = strm_section.get("roots") if isinstance(strm_section.get("roots"), list) else []
    hlink_delete = report.get("hlink_delete") if isinstance(report.get("hlink_delete"), dict) else {}
    filesystem = current_precheck.get("filesystem") if isinstance(current_precheck.get("filesystem"), dict) else {}
    source_roots = filesystem.get("source_roots") if isinstance(filesystem.get("source_roots"), list) else []
    qb = current_precheck.get("qbittorrent") if isinstance(current_precheck.get("qbittorrent"), dict) else {}
    linked_count = int(qb.get("linked_count") or qb.get("matched_count") or 0)
    identity = _post_cleanup_identity_from_paths(
        _paths_from_strm_roots(roots)
        + [
            str(expected.get("required_target_prefix") or ""),
            str(hlink_delete.get("path") or ""),
            str(report.get("title") or ""),
        ]
    )
    source_exists = _bool_string(any(bool(item.get("exists")) for item in source_roots if isinstance(item, dict)))
    if bool(report.get("ok")) and linked_count == 0 and not source_roots:
        source_exists = "false"
    hlink_gone = bool(report.get("ok")) and bool(hlink_delete.get("ok")) and not bool(verification.get("hlink_exists"))
    return {
        "mode": "post-cleanup-gate-summary",
        "source_mode": "cloud-hlink-orphan-cleanup-execute",
        "title": report.get("title", ""),
        "tmdbid": int(expected.get("tmdbid") or identity[0] or 0),
        "season": int(expected.get("season") or identity[1] or 0),
        "status": "post_cleanup_gates_partial",
        "qb_remaining": "0" if bool(report.get("ok")) and linked_count == 0 else str(linked_count),
        "hlink_exists": "false" if hlink_gone else _bool_string(bool(verification.get("hlink_exists"))),
        "source_exists": source_exists,
        "strm_ok": _bool_string(bool(report.get("ok")) and bool(strm_report.get("ok")) and int(combined.get("episode_count") or 0) > 0 and not combined.get("missing_in_range")),
        "episode_count": int(combined.get("episode_count") or expected.get("episode_count") or 0),
        "blockers": sorted(set(_string_list(report.get("blockers")) + _string_list(verification.get("blockers")) + _string_list(current_precheck.get("blockers")))),
        "reports": "cloud-hlink-orphan-cleanup-execute",
    }


def _post_cleanup_item_from_source_multiroot_orphan_cleanup_execute(report: Dict[str, object]) -> Dict[str, object]:
    current_precheck = report.get("current_precheck") if isinstance(report.get("current_precheck"), dict) else {}
    verification = report.get("verification") if isinstance(report.get("verification"), dict) else {}
    expected = current_precheck.get("expected") if isinstance(current_precheck.get("expected"), dict) else {}
    strm_report = verification.get("strm") if isinstance(verification.get("strm"), dict) else current_precheck.get("strm") if isinstance(current_precheck.get("strm"), dict) else {}
    strm_section = strm_report.get("strm") if isinstance(strm_report.get("strm"), dict) else {}
    combined = strm_section.get("combined") if isinstance(strm_section.get("combined"), dict) else {}
    roots = strm_section.get("roots") if isinstance(strm_section.get("roots"), list) else []
    source_roots = verification.get("source_roots") if isinstance(verification.get("source_roots"), list) else []
    hlink_roots = verification.get("hlink_roots") if isinstance(verification.get("hlink_roots"), list) else []
    qb = current_precheck.get("qbittorrent") if isinstance(current_precheck.get("qbittorrent"), dict) else {}
    linked_count = int(qb.get("linked_count") or qb.get("matched_count") or 0)
    identity = _post_cleanup_identity_from_paths(
        _paths_from_strm_roots(roots)
        + _string_list(expected.get("source_roots") if isinstance(expected.get("source_roots"), list) else [])
        + [str(expected.get("required_target_prefix") or ""), str(report.get("title") or "")]
    )
    return {
        "mode": "post-cleanup-gate-summary",
        "source_mode": "cloud-source-orphan-multiroot-cleanup-execute",
        "title": report.get("title", ""),
        "tmdbid": int(expected.get("tmdbid") or identity[0] or 0),
        "season": int(identity[1] or 0),
        "status": "post_cleanup_gates_partial",
        "qb_remaining": "0" if bool(report.get("ok")) and linked_count == 0 else str(linked_count),
        "hlink_exists": _bool_string(any(bool(item.get("exists")) for item in hlink_roots if isinstance(item, dict))),
        "source_exists": _bool_string(any(bool(item.get("exists")) for item in source_roots if isinstance(item, dict))),
        "strm_ok": _bool_string(bool(report.get("ok")) and bool(strm_report.get("ok")) and int(combined.get("episode_count") or 0) > 0 and not combined.get("missing_in_range")),
        "episode_count": int(combined.get("episode_count") or expected.get("episode_count") or 0),
        "blockers": sorted(set(_string_list(report.get("blockers")) + _string_list(verification.get("blockers")) + _string_list(current_precheck.get("blockers")))),
        "reports": "cloud-source-orphan-multiroot-cleanup-execute",
    }


def _post_cleanup_item_from_no_hash_local_absent_verify(report: Dict[str, object]) -> Dict[str, object]:
    expected = report.get("expected") if isinstance(report.get("expected"), dict) else {}
    filesystem = report.get("filesystem") if isinstance(report.get("filesystem"), dict) else {}
    qb = report.get("qbittorrent") if isinstance(report.get("qbittorrent"), dict) else {}
    mp_history = report.get("moviepilot") if isinstance(report.get("moviepilot"), dict) else {}
    strm = report.get("strm") if isinstance(report.get("strm"), dict) else {}
    strm_section = strm.get("strm") if isinstance(strm.get("strm"), dict) else {}
    combined = strm_section.get("combined") if isinstance(strm_section.get("combined"), dict) else {}
    roots = strm_section.get("roots") if isinstance(strm_section.get("roots"), list) else []
    identity = _post_cleanup_identity_from_paths(_paths_from_strm_roots(roots) + [str(expected.get("required_target_prefix") or "")])
    source_roots = filesystem.get("source_roots") if isinstance(filesystem.get("source_roots"), list) else []
    hlink_roots = filesystem.get("hlink_roots") if isinstance(filesystem.get("hlink_roots"), list) else []
    return {
        "mode": "post-cleanup-gate-summary",
        "source_mode": "no-hash-local-absent-verify",
        "title": report.get("title", ""),
        "tmdbid": int(expected.get("tmdbid") or identity[0] or 0),
        "season": int(expected.get("season") or identity[1] or 0),
        "status": "post_cleanup_gates_partial",
        "qb_remaining": str(int(qb.get("matched_count") or 0)),
        "hlink_exists": _bool_string(any(bool(item.get("exists")) for item in hlink_roots if isinstance(item, dict))),
        "source_exists": _bool_string(any(bool(item.get("exists")) for item in source_roots if isinstance(item, dict))),
        "strm_ok": _bool_string(bool(report.get("ok")) and int(combined.get("episode_count") or 0) > 0 and not combined.get("missing_in_range")),
        "mp_history_remaining": str(int(mp_history.get("matched_count") or 0)),
        "episode_count": int(combined.get("episode_count") or expected.get("episode_count") or 0),
        "blockers": _string_list(report.get("blockers")),
        "reports": "no-hash-local-absent-verify",
    }


def _post_cleanup_item_from_empty_hlink_cleanup(report: Dict[str, object]) -> Dict[str, object]:
    expected = report.get("expected") if isinstance(report.get("expected"), dict) else {}
    hlink = report.get("hlink") if isinstance(report.get("hlink"), dict) else {}
    path = str(hlink.get("path") or "")
    identity = _post_cleanup_identity_from_paths([path, str(report.get("title") or "")])
    delete = report.get("delete") if isinstance(report.get("delete"), dict) else {}
    hlink_gone = bool(report.get("ok")) and bool(delete.get("ok"))
    return {
        "mode": "post-cleanup-gate-summary",
        "source_mode": "hlink-empty-root-cleanup",
        "title": report.get("title", ""),
        "tmdbid": int(expected.get("tmdbid") or identity[0] or 0),
        "season": int(identity[1] or 0),
        "status": "post_cleanup_gates_partial",
        "hlink_exists": "false" if hlink_gone else _bool_string(bool(hlink.get("exists"))),
        "blockers": _string_list(report.get("blockers")),
        "reports": "hlink-empty-root-cleanup",
    }


def _normalize_post_cleanup_item(item: Dict[str, object]) -> Dict[str, object]:
    normalized = dict(item)
    title = str(normalized.get("title") or "")
    title_tmdb = _tmdbid_from_text(title)
    title_season = _season_from_text(title)
    if not int(normalized.get("tmdbid") or 0) and title_tmdb:
        normalized["tmdbid"] = title_tmdb
    if not int(normalized.get("season") or normalized.get("season_number") or 0) and title_season:
        normalized["season"] = title_season
    if not normalized.get("season") and normalized.get("season_number"):
        normalized["season"] = normalized.get("season_number")
    if not normalized.get("status"):
        normalized["status"] = _post_cleanup_status(normalized)
    if str(normalized.get("mode") or "") == "post-cleanup-gate-summary" and not normalized.get("result_zh"):
        normalized["result_zh"] = _post_cleanup_verified_result(normalized) if _post_cleanup_gate_values_verified(normalized) else _post_cleanup_partial_result(normalized)
    return normalized


def _merge_post_cleanup_items(left: Dict[str, object], right: Dict[str, object]) -> Dict[str, object]:
    merged = dict(left)
    for key, value in right.items():
        if key in {"blockers", "warnings"}:
            merged[key] = sorted(set(_string_list(merged.get(key)) + _string_list(value)))
            continue
        if key == "reports":
            reports = [part for part in str(merged.get(key) or "").split("; ") if part]
            reports.extend(part for part in str(value or "").split("; ") if part)
            merged[key] = "; ".join(dict.fromkeys(reports))
            continue
        if key in {"qb_remaining", "hlink_exists", "source_exists", "strm_ok", "nfo_ok", "emby_ok", "embedded_subtitle_ok", "embedded_subtitles_required", "mp_history_remaining"}:
            merged[key] = _merge_gate_value(merged.get(key), value)
            continue
        if key == "episode_count":
            merged[key] = max(int(merged.get(key) or 0), int(value or 0))
            continue
        if not merged.get(key) and value not in (None, ""):
            merged[key] = value

    merged["status"] = _merged_post_cleanup_status(merged)
    if merged["status"] == "cleanup_executed_verified":
        merged["result_zh"] = _post_cleanup_verified_result(merged)
    elif str(merged.get("mode") or "") == "post-cleanup-gate-summary":
        merged["result_zh"] = _post_cleanup_partial_result(merged)
    return merged


def _merge_gate_value(left: object, right: object) -> str:
    left_value = str(left or "").lower()
    right_value = str(right or "").lower()
    if right_value in {"true", "false", "0"}:
        return right_value
    return left_value or right_value


def _merged_post_cleanup_status(item: Dict[str, object]) -> str:
    if _post_cleanup_gate_values_verified(item):
        return "cleanup_executed_verified"
    existing = str(item.get("status") or "")
    return existing if existing and existing != "cleanup_executed_verified" else "post_cleanup_gates_partial"


def _post_cleanup_gate_values_verified(item: Dict[str, object]) -> bool:
    expected_values = {
        "qb_remaining": "0",
        "hlink_exists": "false",
        "source_exists": "false",
        "strm_ok": "true",
        "nfo_ok": "true",
        "emby_ok": "true",
    }
    if str(item.get("mp_history_remaining") or "0").lower() not in {"", "0"}:
        return False
    if str(item.get("embedded_subtitles_required") or "").lower() == "true":
        expected_values["embedded_subtitle_ok"] = "true"
    return all(str(item.get(key) or "").lower() == expected for key, expected in expected_values.items())


def _post_cleanup_verified_result(item: Dict[str, object]) -> str:
    episode_count = int(item.get("episode_count") or 0)
    episode_text = f"{episode_count}/{episode_count}" if episode_count else "已"
    subtitle_text = "；必需内封中文字幕通过" if str(item.get("embedded_subtitles_required") or "").lower() == "true" else ""
    return f"已完成清理：qB 种子不存在；本地 hlink/source 均不存在；STRM {episode_text} 完整{subtitle_text}；NFO 中文审计通过；Emby 验证通过"


def _post_cleanup_partial_result(item: Dict[str, object]) -> str:
    missing = []
    for key, label, expected in (
        ("qb_remaining", "qB 清理", "0"),
        ("hlink_exists", "hlink 删除", "false"),
        ("source_exists", "source 删除", "false"),
        ("strm_ok", "STRM 完整性", "true"),
        ("embedded_subtitle_ok", "必需内封中文字幕", "true") if str(item.get("embedded_subtitles_required") or "").lower() == "true" else ("", "", ""),
        ("nfo_ok", "NFO 中文审计", "true"),
        ("emby_ok", "Emby 验证", "true"),
    ):
        if not key:
            continue
        if str(item.get(key) or "").lower() != expected:
            missing.append(label)
    return "清理后证据未凑齐：" + "、".join(missing)


def _post_cleanup_status(item: Dict[str, object]) -> str:
    mode = str(item.get("mode") or "")
    if mode == "post-cleanup-gate-summary":
        return _merged_post_cleanup_status(item)
    if mode == "cloud-hlink-cleanup-execute":
        return "cleanup_executed_verified" if bool(item.get("ok")) else "cleanup_execute_failed"
    if mode in {"mp-cleanup-verify", "no-hash-local-absent-verify", "strm-verify", "strm-embedded-subtitle-audit", "strm-nfo-language-audit", "emby-refresh-verify", "emby-media-updated"}:
        return f"{mode}_ok" if bool(item.get("ok")) else f"{mode}_failed"
    return str(item.get("status") or "")


def _season_from_text(value: str) -> int:
    match = re.search(r"\bSeason\s*0?(\d+)\b", value, flags=re.IGNORECASE)
    if match:
        return int(match.group(1))
    match = re.search(r"\bS0?(\d+)\b", value, flags=re.IGNORECASE)
    return int(match.group(1)) if match else 0


def _paths_from_strm_roots(roots: Sequence[object]) -> List[str]:
    paths: List[str] = []
    for item in roots:
        if isinstance(item, dict):
            path = str(item.get("path") or item.get("prefix") or "")
        else:
            path = str(item or "")
        if path:
            paths.append(path)
    return paths


def _post_cleanup_identity_from_paths(paths: Sequence[str]) -> Tuple[int, int]:
    tmdbid = 0
    season = 0
    for path in paths:
        if not tmdbid:
            tmdbid = _tmdbid_from_text(path)
        if not season:
            season = _season_from_text(path)
        if tmdbid and season:
            break
    return tmdbid, season


def _bool_string(value: bool) -> str:
    return "true" if value else "false"


def _review_post_cleanup_rank(item: Dict[str, object]) -> Tuple[int, int, int]:
    status = str(item.get("status") or "")
    status_rank = {
        "cleanup_executed_verified": 6,
        "cleanup_executed": 5,
        "manual_review_required": 4,
    }.get(status, 2 if bool(item.get("ok")) else 1)
    gate_score = sum(
        1
        for key, expected in (
            ("qb_remaining", "0"),
            ("hlink_exists", "false"),
            ("source_exists", "false"),
            ("strm_ok", "true"),
            ("nfo_ok", "true"),
            ("emby_ok", "true"),
        )
        if str(item.get(key) or "").lower() == expected
    )
    return status_rank, gate_score, -int(item.get("post_cleanup_report_index") or 0)


def _post_cleanup_verified(item: Dict[str, object]) -> bool:
    if not item:
        return False
    if str(item.get("status") or "") != "cleanup_executed_verified":
        return False
    return _post_cleanup_gate_values_verified(item)


def _batch_review_row(
    source_index: int,
    item: Dict[str, object],
    preview_item: Dict[str, object],
    transfer_item: Dict[str, object],
    finalize_item: Dict[str, object],
    post_cleanup_item: Dict[str, object],
) -> Dict[str, object]:
    diagnostics = item.get("candidate_diagnostics") if isinstance(item.get("candidate_diagnostics"), dict) else {}
    best_candidate = diagnostics.get("best_candidate") if isinstance(diagnostics.get("best_candidate"), dict) else {}
    recommended = item.get("recommended_candidate") if isinstance(item.get("recommended_candidate"), dict) else {}
    decision = _review_decision(item, preview_item, transfer_item, finalize_item, post_cleanup_item)
    reasons = sorted(
        set(
            _string_list(item.get("review_reasons"))
            + _string_list(item.get("blockers"))
            + _string_list(item.get("cleanup_preview_blockers"))
            + _string_list(transfer_item.get("blockers"))
            + _string_list(finalize_item.get("blockers"))
            + _review_post_cleanup_reasons(post_cleanup_item)
            + _review_preview_reasons(preview_item, decision)
            + _review_transfer_reasons(transfer_item)
        )
    )
    next_action = _review_next_action(decision, reasons)
    return {
        "source_index": source_index,
        "decision": decision,
        "next_action": next_action,
        "bucket": item.get("bucket", ""),
        "state": item.get("state", ""),
        "title": item.get("title", ""),
        "tmdbid": item.get("tmdbid", ""),
        "season": item.get("season", ""),
        "cloud_status": item.get("cloud_status", ""),
        "size": item.get("size", ""),
        "size_bytes": int(item.get("size_bytes") or 0),
        "expected_episode_count": item.get("expected_episode_count", ""),
        "expected_episodes": _episode_cell(item.get("expected_episodes")),
        "reason_summary": "; ".join(reasons),
        "review_reasons": "; ".join(_string_list(item.get("review_reasons"))),
        "blockers": "; ".join(_string_list(item.get("blockers"))),
        "candidate_count": item.get("candidate_count", ""),
        "search_result_count": diagnostics.get("search_result_count", "") if diagnostics else "",
        "search_warnings": "; ".join(_string_list(diagnostics.get("search_warnings"))) if diagnostics else "",
        "recommended_candidate_title": recommended.get("title", "") if recommended else "",
        "recommended_candidate_score": recommended.get("score", "") if recommended else "",
        "recommended_candidate_size_delta_ratio": recommended.get("size_delta_ratio", "") if recommended else "",
        "best_candidate_title": best_candidate.get("title", "") if best_candidate else "",
        "best_candidate_score": best_candidate.get("score", "") if best_candidate else "",
        "best_candidate_size_delta_ratio": best_candidate.get("size_delta_ratio", "") if best_candidate else "",
        "best_candidate_blockers": "; ".join(_string_list(best_candidate.get("blockers"))) if best_candidate else "",
        "preview_status": preview_item.get("status", "") if preview_item else "",
        "preview_episode_count": preview_item.get("preview_episode_count", "") if preview_item else "",
        "preview_missing_expected": _episode_cell(preview_item.get("preview_missing_expected")) if preview_item else "",
        "preview_unexpected_episodes": _episode_cell(preview_item.get("preview_unexpected_episodes")) if preview_item else "",
        "preview_blockers": "; ".join(_string_list(preview_item.get("preview_blockers"))) if preview_item else "",
        "transfer_status": transfer_item.get("status", "") if transfer_item else "",
        "transfer_last_stage": _review_transfer_last_stage(transfer_item),
        "transfer_blockers": "; ".join(_string_list(transfer_item.get("blockers"))) if transfer_item else "",
        "transfer_stage_reports": _stage_reports_cell(transfer_item.get("stage_reports")) if transfer_item else "",
        "finalize_status": finalize_item.get("status", "") if finalize_item else "",
        "finalize_last_stage": _review_last_stage(finalize_item),
        "finalize_blockers": "; ".join(_string_list(finalize_item.get("blockers"))) if finalize_item else "",
        "finalize_cleanup_unlinked_videos": " | ".join(_string_list(finalize_item.get("cleanup_unlinked_video_sample"))) if finalize_item else "",
        "finalize_cleanup_blocked_source_roots": _blocked_source_roots_cell(finalize_item.get("cleanup_blocked_source_roots")) if finalize_item else "",
        "post_cleanup_status": post_cleanup_item.get("status", "") if post_cleanup_item else "",
        "post_cleanup_result": post_cleanup_item.get("result_zh", "") if post_cleanup_item else "",
        "post_cleanup_reports": post_cleanup_item.get("reports", "") if post_cleanup_item else "",
        "cloud_media_path": item.get("cloud_media_path", ""),
        "strm_root": item.get("strm_root", ""),
        "source_paths": " | ".join(_string_list(item.get("source_paths"))),
    }


def _review_row_with_prior_decision(row: Dict[str, object], prior: Dict[str, object]) -> Dict[str, object]:
    prior_decision = str(prior.get("decision") or "")
    if not prior_decision or not _review_row_can_preserve_prior(row, prior):
        return row
    merged = dict(row)
    merged["decision"] = prior_decision
    prior_next_action = str(prior.get("next_action") or "")
    merged["next_action"] = prior_next_action or _review_next_action(prior_decision, _string_list(row.get("reason_summary")))
    prior_reason = str(prior.get("reason_summary") or "")
    current_reason = str(merged.get("reason_summary") or "")
    merged["reason_summary"] = _join_reason_summary(prior_reason, current_reason)
    for field in (
        "review_reasons",
        "preview_status",
        "preview_episode_count",
        "preview_missing_expected",
        "preview_unexpected_episodes",
        "preview_blockers",
        "transfer_status",
        "transfer_last_stage",
        "transfer_blockers",
        "transfer_stage_reports",
        "finalize_status",
        "finalize_last_stage",
        "finalize_blockers",
        "finalize_cleanup_unlinked_videos",
        "finalize_cleanup_blocked_source_roots",
        "post_cleanup_status",
        "post_cleanup_result",
        "post_cleanup_reports",
    ):
        if not merged.get(field) and prior.get(field):
            merged[field] = prior.get(field)
    merged["prior_review_decision"] = prior_decision
    if prior.get("prior_review_report_index"):
        merged["prior_review_report_index"] = prior.get("prior_review_report_index")
    return merged


def _review_row_can_preserve_prior(row: Dict[str, object], prior: Dict[str, object]) -> bool:
    decision = str(row.get("decision") or "")
    preserve_over_current_decisions = {
        "manual_review_preview_blocked",
        "manual_review_transfer_failed",
        "blocked_after_transfer_run",
        "ready_for_transfer_approval",
        "blocked_after_finalize_gates",
        "ready_for_cleanup_approval",
        "done_already_cleaned_noop",
        "done_cleanup_executed",
        "done_cleanup_verified",
        "skipped_manual_exclusion",
    }
    if decision in preserve_over_current_decisions:
        return False
    if decision == "ready_for_receive_plan":
        current_rank = PRIOR_REVIEW_DECISION_RANK.get(decision, 0)
        prior_rank = PRIOR_REVIEW_DECISION_RANK.get(str(prior.get("decision") or ""), 0)
        return (
            prior_rank > current_rank
            and str(row.get("transfer_status") or "") == ""
            and str(row.get("finalize_status") or "") == ""
            and str(row.get("post_cleanup_status") or "") == ""
        )
    preview_status = str(row.get("preview_status") or "")
    if preview_status and preview_status not in {"planned_preview", "skipped_preview"}:
        return False
    evidence_fields = ("transfer_status", "finalize_status", "post_cleanup_status")
    return not any(str(row.get(field) or "") for field in evidence_fields)


def _join_reason_summary(*values: str) -> str:
    reasons: List[str] = []
    seen: Set[str] = set()
    for value in values:
        for reason in _reason_summary_list(value):
            if reason and reason not in seen:
                seen.add(reason)
                reasons.append(reason)
    return "; ".join(reasons)


def _reason_summary_list(value: object) -> List[str]:
    if isinstance(value, list):
        raw = [str(item) for item in value]
    else:
        raw = re.split(r"[;|]", str(value or ""))
    return [item.strip() for item in raw if item.strip()]


def _review_decision(
    item: Dict[str, object],
    preview_item: Dict[str, object],
    transfer_item: Dict[str, object],
    finalize_item: Dict[str, object],
    post_cleanup_item: Dict[str, object],
) -> str:
    if str(item.get("bucket") or "") == MANUAL_EXCLUSION:
        return "skipped_manual_exclusion"

    if _post_cleanup_verified(post_cleanup_item):
        return "done_cleanup_verified"

    finalize_status = str(finalize_item.get("status") or "")
    if finalize_status == "already_cleaned_noop":
        return "done_already_cleaned_noop"
    if finalize_status == "cleanup_executed":
        return "done_cleanup_executed"
    if finalize_status == "cleanup_waiting_for_approval":
        return "ready_for_cleanup_approval"
    if finalize_status:
        return "blocked_after_finalize_gates"

    transfer_status = str(transfer_item.get("status") or "")
    if transfer_status == "organized_requires_finalize":
        return "ready_for_finalize_gates"
    if transfer_status == "transfer_approval_required":
        return "ready_for_transfer_approval"
    if transfer_status == "manual_review_missing_embedded_chinese_subtitles":
        return "manual_review_missing_embedded_chinese_subtitles"
    if transfer_status.startswith("failed_"):
        return "manual_review_transfer_failed"
    if transfer_status:
        return "blocked_after_transfer_run"

    preview_status = str(preview_item.get("status") or "")
    prior_review_decision = str(preview_item.get("review_decision") or "")
    if preview_status == "skipped_preview" and prior_review_decision in PRESERVED_PREVIEW_REVIEW_DECISIONS:
        return prior_review_decision
    if preview_status == "preview_ready_for_receive":
        return "ready_for_receive_plan"
    if preview_status == "preview_blocked":
        return "manual_review_preview_blocked"

    bucket = str(item.get("bucket") or "")
    if bucket == AUTO_CLEANUP:
        return "ready_for_finalize_gates"
    if bucket == AUTO_TRANSFER:
        return "ready_for_share_preview"
    if bucket == MANUAL_REVIEW:
        return "manual_review_required"
    return "skipped"


def _review_preview_reasons(preview_item: Dict[str, object], decision: str) -> List[str]:
    if not preview_item:
        return []
    status = str(preview_item.get("status") or "")
    if status == "preview_blocked":
        return _string_list(preview_item.get("preview_blockers"))
    if decision.startswith("manual_review") and status == "skipped_preview":
        return _string_list(preview_item.get("skip_reasons"))
    return []


def _review_transfer_reasons(transfer_item: Dict[str, object]) -> List[str]:
    if not transfer_item:
        return []
    reasons = _string_list(transfer_item.get("blockers"))
    status = str(transfer_item.get("status") or "")
    if status and status not in reasons:
        reasons.append(status)
    return reasons


def _review_post_cleanup_reasons(post_cleanup_item: Dict[str, object]) -> List[str]:
    if not post_cleanup_item:
        return []
    reasons = _string_list(post_cleanup_item.get("blockers"))
    result = str(post_cleanup_item.get("result_zh") or "")
    if result:
        reasons.append(result)
    status = str(post_cleanup_item.get("status") or "")
    if status and status != "cleanup_executed_verified":
        reasons.append(status)
    return reasons


def _review_next_action(decision: str, reasons: Sequence[str]) -> str:
    if decision == "skipped_manual_exclusion":
        return "用户指定跳过；不转存、不 finalize、不清理本地"
    if decision == "done_cleanup_verified":
        return "已完成并复核清理，保留报告归档"
    if decision == "done_already_cleaned_noop":
        return "已确认本地/qB 此前已清理，保留 no-op 验证报告归档"
    if decision == "done_cleanup_executed":
        return "已完成清理，保留报告归档"
    if decision == "ready_for_cleanup_approval":
        return "复核 finalize 报告后，可进入显式清理审批"
    if decision == "blocked_after_finalize_gates":
        return "先处理 finalize 阶段阻断，再重新运行 finalize"
    if decision == "ready_for_receive_plan":
        return "生成 receive plan，审批后由批量 runner 接收并整理"
    if decision == "ready_for_transfer_approval":
        return "复核 receive/browse 报告后，可显式批准 MV3 整理和 STRM 生成"
    if decision == "manual_review_missing_embedded_chinese_subtitles":
        return "staging 实体视频未通过媒体流字幕策略；不要整理生成 STRM，不要清理本地，人工换源或显式处理 staging"
    if decision == "manual_review_transfer_failed":
        return "转存或整理失败；换分享源/重新搜索后再跑，不要清理本地"
    if decision == "blocked_after_transfer_run":
        return "先处理 transfer-run 阶段阻断，再重新运行批量转存"
    if decision == "manual_review_preview_blocked":
        return "人工核对分享内容、缺失集和候选标题"
    if decision == "ready_for_finalize_gates":
        return "运行 batch-finalize-plan/run，只刮削 STRM 并验证 Emby"
    if decision == "ready_for_share_preview":
        return "运行 batch-share-preview，再决定是否接收"
    if "identity_or_season_requires_review" in reasons:
        return "先补 TMDB/季号身份映射，再重新 cloud-check/batch-plan"
    if "no_recommended_mv3_share_candidate" in reasons:
        return "继续扩展 MV3 搜索或人工指定分享候选"
    if "episode_coverage_unclear" in reasons:
        return "先做只读分享预览确认集数"
    if "possible_chinese_subtitle_mismatch" in reasons or "season_mismatch" in reasons:
        return "候选疑似错剧或错季，人工确认前不要转存"
    if "remote_size_not_similar_enough" in reasons or "size_far_from_local" in reasons:
        return "体积差异较大，人工确认版本/清晰度后再处理"
    return "保留本地，等待更多证据"


def _review_last_stage(item: Dict[str, object]) -> str:
    stages = item.get("stages") if isinstance(item.get("stages"), list) else []
    if not stages:
        return ""
    last = stages[-1]
    return str(last.get("stage") or "") if isinstance(last, dict) else ""


def _review_transfer_last_stage(item: Dict[str, object]) -> str:
    reports = item.get("stage_reports") if isinstance(item.get("stage_reports"), dict) else {}
    if not reports:
        return ""
    stage_order = [
        "share_receive",
        "received_browse",
        "staging_embedded_subtitle",
        "organize_transfer",
        "organized_browse_verify",
        "staging_browse_verify",
    ]
    for stage in reversed(stage_order):
        if reports.get(stage):
            return stage
    return str(next(reversed(reports.keys()))) if reports else ""


def _stage_reports_cell(value: object) -> str:
    if not isinstance(value, dict):
        return ""
    parts = [f"{key}:{path}" for key, path in value.items() if str(path)]
    return " | ".join(parts)


def _episode_cell(value: object) -> str:
    episodes = _int_list(value)
    if not episodes:
        return ""
    ranges: List[str] = []
    start = episodes[0]
    previous = episodes[0]
    for episode in episodes[1:]:
        if episode == previous + 1:
            previous = episode
            continue
        ranges.append(f"{start}-{previous}" if start != previous else str(start))
        start = previous = episode
    ranges.append(f"{start}-{previous}" if start != previous else str(start))
    suffix = f" ({len(episodes)}集)" if len(episodes) > 20 else ""
    return ",".join(ranges) + suffix


def _blocked_source_roots_cell(value: object) -> str:
    if not isinstance(value, list):
        return ""
    parts: List[str] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        video_count = int(item.get("video_count") or 0)
        linked_count = int(item.get("linked_hlink_video_count") or 0)
        if path:
            parts.append(f"{path} ({linked_count}/{video_count} linked)")
    return " | ".join(parts)


def _strip_identity_suffix(value: str) -> str:
    import re

    text = re.sub(r"\s*\{tmdbid=\d+\}", "", value or "", flags=re.IGNORECASE)
    return " ".join(text.split())


def _tmdbid_from_text(text: str) -> int:
    import re

    match = re.search(r"\{tmdbid=(\d+)\}", text or "", re.IGNORECASE)
    return int(match.group(1)) if match else 0


def normalize_manual_exclusions(raw: object) -> List[Dict[str, object]]:
    records = raw.get("manual_exclusions", raw) if isinstance(raw, dict) else raw
    if not isinstance(records, list):
        return []
    normalized: List[Dict[str, object]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        title = str(record.get("title") or record.get("title_contains") or "").strip()
        tmdbid = int(record.get("tmdbid") or record.get("tmdb_id") or 0)
        season = int(record.get("season") or 0)
        reason = str(record.get("reason") or record.get("note") or "manual_exclusion").strip() or "manual_exclusion"
        if not title and tmdbid <= 0:
            continue
        normalized.append(
            {
                "title": title,
                "title_contains": str(record.get("title_contains") or title).strip(),
                "tmdbid": tmdbid,
                "season": season,
                "reason": reason,
            }
        )
    return normalized


def match_manual_exclusion(item: Dict[str, object], exclusions: Sequence[Dict[str, object]]) -> Dict[str, object]:
    title = str(item.get("title") or "")
    lowered_title = _strip_identity_suffix(title).lower()
    tmdbid = int(item.get("tmdbid") or 0)
    season = int(item.get("season") or 0)
    for exclusion in exclusions:
        exclusion_tmdbid = int(exclusion.get("tmdbid") or 0)
        exclusion_season = int(exclusion.get("season") or 0)
        title_contains = str(exclusion.get("title_contains") or exclusion.get("title") or "").strip().lower()
        tmdb_matches = exclusion_tmdbid <= 0 or exclusion_tmdbid == tmdbid
        season_matches = exclusion_season <= 0 or exclusion_season == season
        title_matches = not title_contains or title_contains in lowered_title or title_contains in title.lower()
        if tmdb_matches and season_matches and title_matches:
            return dict(exclusion)
    return {}


def _batch_item_with_manual_exclusion(item: Dict[str, object], exclusion: Dict[str, object]) -> Dict[str, object]:
    row = dict(item)
    reason = _manual_exclusion_reason(exclusion)
    row["bucket"] = MANUAL_EXCLUSION
    row["state"] = "skipped_by_manual_exclusion"
    row["manual_exclusion"] = {
        "title": str(exclusion.get("title") or exclusion.get("title_contains") or ""),
        "tmdbid": int(exclusion.get("tmdbid") or 0),
        "season": int(exclusion.get("season") or 0),
        "reason": reason,
    }
    row["review_reasons"] = sorted(set(_string_list(row.get("review_reasons")) + [reason]))
    row["blockers"] = sorted(set(_string_list(row.get("blockers")) + ["manual_exclusion"]))
    row["next_actions"] = []
    return row


def _finalize_plan_row_with_manual_exclusion(item: Dict[str, object], exclusion: Dict[str, object]) -> Dict[str, object]:
    row = dict(item)
    reason = _manual_exclusion_reason(exclusion)
    row["status"] = "skipped_finalize"
    row["manual_exclusion"] = {
        "title": str(exclusion.get("title") or exclusion.get("title_contains") or ""),
        "tmdbid": int(exclusion.get("tmdbid") or 0),
        "season": int(exclusion.get("season") or 0),
        "reason": reason,
    }
    row["skip_reasons"] = sorted(set(_string_list(row.get("skip_reasons")) + [reason]))
    row["blockers"] = sorted(set(_string_list(row.get("blockers")) + ["manual_exclusion"]))
    row["commands"] = []
    return row


def _finalize_plan_row_with_prior_review(item: Dict[str, object], review_item: Dict[str, object]) -> Dict[str, object]:
    if item.get("status") != "planned_finalize":
        return item
    decision = str(review_item.get("decision") or "")
    if decision not in FINALIZE_BLOCKING_REVIEW_DECISIONS:
        return item
    row = dict(item)
    row["status"] = "skipped_finalize"
    row["review_decision"] = decision
    if review_item.get("prior_review_report_index"):
        row["prior_review_report_index"] = review_item.get("prior_review_report_index")
    row["skip_reasons"] = sorted(set(_string_list(row.get("skip_reasons")) + [f"review_decision_blocked:{decision}"]))
    row["blockers"] = sorted(set(_string_list(row.get("blockers")) + ["prior_review_decision"]))
    row["commands"] = []
    return row


def _finalize_run_manual_exclusion_row(item: Dict[str, object], exclusion: Dict[str, object]) -> Dict[str, object]:
    reason = _manual_exclusion_reason(exclusion)
    return {
        "status": "skipped_manual_exclusion",
        "title": str(item.get("title") or ""),
        "tmdbid": int(item.get("tmdbid") or 0),
        "season": int(item.get("season") or 0),
        "expected_episode_count": int(item.get("expected_episode_count") or 0),
        "source_paths": _string_list(item.get("source_paths")),
        "source_qb_hashes": _string_list(item.get("source_qb_hashes")),
        "hlink_root": str(item.get("hlink_root") or ""),
        "strm_root": str(item.get("strm_root") or ""),
        "mp_strm_root": str(item.get("mp_strm_root") or item.get("service_strm_root") or item.get("strm_root") or ""),
        "service_strm_root": str(item.get("service_strm_root") or item.get("strm_root") or ""),
        "cloud_title_path": str(item.get("cloud_title_path") or ""),
        "cloud_season_path": str(item.get("cloud_media_path") or item.get("strm_target_prefix") or ""),
        "required_target_prefix": str(item.get("strm_target_prefix") or item.get("required_target_prefix") or ""),
        "blockers": ["manual_exclusion"],
        "warnings": [reason],
        "manual_exclusion": {
            "title": str(exclusion.get("title") or exclusion.get("title_contains") or ""),
            "tmdbid": int(exclusion.get("tmdbid") or 0),
            "season": int(exclusion.get("season") or 0),
            "reason": reason,
        },
        "stages": [
            {
                "stage": "manual_exclusion",
                "ok": True,
                "mode": "manual-exclusion",
                "blockers": ["manual_exclusion"],
                "warnings": [reason],
            }
        ],
    }


def _manual_exclusion_reason(exclusion: Dict[str, object]) -> str:
    return str(exclusion.get("reason") or "manual_exclusion").strip() or "manual_exclusion"


def _string_list(value: object) -> List[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item)]


def _normalize_embedded_subtitle_policy(value: str) -> str:
    normalized = str(value or "auto").strip().lower().replace("_", "-")
    aliases = {
        "require": "required",
        "strict": "required",
        "skip": "disabled",
        "off": "disabled",
        "none": "disabled",
    }
    normalized = aliases.get(normalized, normalized)
    return normalized if normalized in {"auto", "required", "disabled"} else "auto"


def _embedded_subtitles_required_from_report(report: Dict[str, object]) -> bool:
    expected = report.get("expected") if isinstance(report.get("expected"), dict) else {}
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    policy = _normalize_embedded_subtitle_policy(str(expected.get("embedded_subtitle_policy") or "required"))
    if policy == "disabled":
        return False
    if policy == "required":
        return True
    return int(summary.get("missing_chinese_embedded_subtitle_count") or 0) == 0


def _first_hlink_path(paths: Sequence[str]) -> str:
    for path in paths:
        if "/hlink/" in path.replace("\\", "/"):
            return str(path).rstrip("/")
    for path in paths:
        hlink_path = _source_path_to_hlink_variant(str(path))
        if hlink_path:
            return hlink_path
    return str(paths[0]).rstrip("/") if paths else ""


def _preferred_hlink_root(item: Dict[str, object], source_paths: Sequence[str]) -> str:
    explicit = str(item.get("hlink_root") or "").rstrip("/")
    if explicit and "/hlink/" in explicit.replace("\\", "/"):
        return explicit
    from_sources = _first_hlink_path(source_paths)
    if from_sources:
        return from_sources
    return explicit


def _int_list(value: object) -> List[int]:
    if not isinstance(value, list):
        return []
    return [int(item) for item in value if isinstance(item, int) or str(item).isdigit()]


def _env_arg(env_file: str) -> str:
    return f'--env-file "{env_file}" ' if env_file else ""


def _env_arg_q(env_file: str) -> str:
    return f"--env-file {_q(env_file)} " if env_file else ""


def _q(value: object) -> str:
    return shlex.quote(str(value))


def _report_prefix(title: str, tmdbid: int, season: int) -> str:
    slug = re.sub(r"[^0-9A-Za-z一-龥]+", "-", _strip_identity_suffix(title)).strip("-")
    if not slug:
        slug = "series"
    return f"{slug}-{tmdbid}-s{season:02d}"


def _escape_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def _render_markdown(plan: Dict[str, object]) -> str:
    lines = [
        "# Series Cloud Archiver Batch Plan",
        "",
        f"- Mode: `{plan.get('mode', '')}`",
        f"- Planned items: `{plan.get('planned_items', 0)}` / `{plan.get('total_items_before_limit', 0)}`",
        f"- Bucket counts: `{plan.get('bucket_counts', {})}`",
        "- Safety: readonly state plan only; no cloud write, scrape, Emby refresh, qB action, hlink/source deletion, or filesystem deletion is performed.",
        "",
    ]
    warnings = plan.get("warnings")
    if isinstance(warnings, list) and warnings:
        lines.extend(["## Warnings", ""])
        lines.extend(f"- `{warning}`" for warning in warnings)
        lines.append("")

    lines.extend(
        [
            "## Items",
            "",
            "| Bucket | Size | TMDB | S | Episodes | Title | Reason |",
            "| --- | ---: | ---: | ---: | ---: | --- | --- |",
        ]
    )
    for item in plan.get("items", []):
        if not isinstance(item, dict):
            continue
        reason = ", ".join(_string_list(item.get("review_reasons")) + _string_list(item.get("blockers")))
        lines.append(
            "| {bucket} | {size} | {tmdbid} | {season} | {episodes} | {title} | {reason} |".format(
                bucket=item.get("bucket", ""),
                size=item.get("size", ""),
                tmdbid=item.get("tmdbid") or "",
                season=item.get("season") or "",
                episodes=item.get("expected_episode_count") or "",
                title=str(item.get("title") or "").replace("|", "\\|"),
                reason=reason.replace("|", "\\|"),
            )
        )
    lines.append("")
    lines.append("## Next")
    lines.append("")
    lines.append("Run generated next-action commands only as dry-runs first. Approved write/delete flags are intentionally absent from this report.")
    return "\n".join(lines)


def _render_csv(plan: Dict[str, object]) -> str:
    fieldnames = [
        "bucket",
        "state",
        "title",
        "tmdbid",
        "season",
        "size",
        "expected_episode_count",
        "review_reasons",
        "blockers",
        "candidate_count",
        "merged_duplicate_count",
        "recommended_candidate_title",
        "recommended_candidate_score",
        "recommended_candidate_size_delta_ratio",
        "best_candidate_title",
        "best_candidate_score",
        "best_candidate_size_delta_ratio",
        "best_candidate_blockers",
        "candidate_blocker_counts",
        "candidate_reason_counts",
        "search_ok",
        "search_result_count",
        "search_warnings",
        "cleanup_preview_ready",
        "cleanup_preview_blockers",
        "cloud_media_path",
        "strm_root",
        "source_paths",
    ]
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for item in plan.get("items", []):
        if not isinstance(item, dict):
            continue
        candidate = item.get("recommended_candidate") if isinstance(item.get("recommended_candidate"), dict) else {}
        diagnostics = item.get("candidate_diagnostics") if isinstance(item.get("candidate_diagnostics"), dict) else {}
        best_candidate = diagnostics.get("best_candidate") if isinstance(diagnostics.get("best_candidate"), dict) else {}
        writer.writerow(
            {
                "bucket": item.get("bucket", ""),
                "state": item.get("state", ""),
                "title": item.get("title", ""),
                "tmdbid": item.get("tmdbid", ""),
                "season": item.get("season", ""),
                "size": item.get("size", ""),
                "expected_episode_count": item.get("expected_episode_count", ""),
                "review_reasons": "; ".join(_string_list(item.get("review_reasons"))),
                "blockers": "; ".join(_string_list(item.get("blockers"))),
                "candidate_count": item.get("candidate_count", ""),
                "merged_duplicate_count": item.get("merged_duplicate_count", ""),
                "recommended_candidate_title": candidate.get("title", "") if candidate else "",
                "recommended_candidate_score": candidate.get("score", "") if candidate else "",
                "recommended_candidate_size_delta_ratio": candidate.get("size_delta_ratio", "") if candidate else "",
                "best_candidate_title": best_candidate.get("title", "") if best_candidate else "",
                "best_candidate_score": best_candidate.get("score", "") if best_candidate else "",
                "best_candidate_size_delta_ratio": best_candidate.get("size_delta_ratio", "") if best_candidate else "",
                "best_candidate_blockers": "; ".join(_string_list(best_candidate.get("blockers"))) if best_candidate else "",
                "candidate_blocker_counts": _counter_cell(diagnostics.get("candidate_blocker_counts")),
                "candidate_reason_counts": _counter_cell(diagnostics.get("candidate_reason_counts")),
                "search_ok": diagnostics.get("search_ok", "") if diagnostics else "",
                "search_result_count": diagnostics.get("search_result_count", "") if diagnostics else "",
                "search_warnings": "; ".join(_string_list(diagnostics.get("search_warnings"))) if diagnostics else "",
                "cleanup_preview_ready": item.get("cleanup_preview_ready", ""),
                "cleanup_preview_blockers": "; ".join(_string_list(item.get("cleanup_preview_blockers"))),
                "cloud_media_path": item.get("cloud_media_path", ""),
                "strm_root": item.get("strm_root", ""),
                "source_paths": " | ".join(_string_list(item.get("source_paths"))),
            }
        )
    return output.getvalue().rstrip("\r\n")


def _render_review_markdown(report: Dict[str, object]) -> str:
    lines = [
        "# Batch Human Review Report",
        "",
        f"- Mode: `{report.get('mode', '')}`",
        f"- Total items: `{report.get('total_items', 0)}`",
        f"- Decision counts: `{report.get('decision_counts', {})}`",
        f"- Bucket counts: `{report.get('bucket_counts', {})}`",
        "- Safety: readonly report only; no scan, network call, write, or delete action is performed.",
        "",
        "| Decision | Size | TMDB | S | Episodes | Title | Reason | Next action |",
        "| --- | ---: | ---: | ---: | ---: | --- | --- | --- |",
    ]
    for item in report.get("items", []):
        if not isinstance(item, dict):
            continue
        lines.append(
            "| {decision} | {size} | {tmdbid} | {season} | {episodes} | {title} | {reason} | {next_action} |".format(
                decision=item.get("decision", ""),
                size=item.get("size", ""),
                tmdbid=item.get("tmdbid") or "",
                season=item.get("season") or "",
                episodes=item.get("expected_episode_count") or "",
                title=_escape_cell(str(item.get("title") or "")),
                reason=_escape_cell(str(item.get("reason_summary") or "")),
                next_action=_escape_cell(str(item.get("next_action") or "")),
            )
        )
    return "\n".join(lines)


def _render_review_csv(report: Dict[str, object]) -> str:
    fieldnames = [
        "decision",
        "next_action",
        "bucket",
        "state",
        "title",
        "tmdbid",
        "season",
        "cloud_status",
        "size",
        "size_bytes",
        "expected_episode_count",
        "expected_episodes",
        "reason_summary",
        "review_reasons",
        "blockers",
        "candidate_count",
        "search_result_count",
        "search_warnings",
        "recommended_candidate_title",
        "recommended_candidate_score",
        "recommended_candidate_size_delta_ratio",
        "best_candidate_title",
        "best_candidate_score",
        "best_candidate_size_delta_ratio",
        "best_candidate_blockers",
        "preview_status",
        "preview_episode_count",
        "preview_missing_expected",
        "preview_unexpected_episodes",
        "preview_blockers",
        "transfer_status",
        "transfer_last_stage",
        "transfer_blockers",
        "transfer_stage_reports",
        "finalize_status",
        "finalize_last_stage",
        "finalize_blockers",
        "finalize_cleanup_unlinked_videos",
        "finalize_cleanup_blocked_source_roots",
        "post_cleanup_status",
        "post_cleanup_result",
        "post_cleanup_reports",
        "cloud_media_path",
        "strm_root",
        "source_paths",
    ]
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for item in report.get("items", []):
        if isinstance(item, dict):
            writer.writerow({name: item.get(name, "") for name in fieldnames})
    return output.getvalue().rstrip("\r\n")


def _counter_cell(value: object) -> str:
    if not isinstance(value, dict):
        return ""
    parts = []
    for key, count in sorted(value.items(), key=lambda item: str(item[0])):
        if not str(key):
            continue
        parts.append(f"{key}:{int(count or 0)}")
    return "; ".join(parts)
