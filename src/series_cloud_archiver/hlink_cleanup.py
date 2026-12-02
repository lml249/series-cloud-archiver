from __future__ import annotations

import json
import re
import shutil
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .cleanup_verify import verify_strm_paths
from .episode import episode_signal, is_video_file
from .models import EpisodeSignal, FileSystemSeries
from .mv3 import verify_mv3_cloud_media_sidecars
from .qbittorrent import QBClient, fetch_qb_evidence, match_torrent


MIN_SIZE_ONLY_INODE_MATCH_BYTES = 64 * 1024 * 1024
FULL_HASH_PATTERN = re.compile(r"(?i)^(?:[a-f0-9]{40}|[a-f0-9]{64})$")


def preview_cloud_hlink_cleanup(
    title: str,
    hlink_root: str,
    strm_root: str,
    expected_tmdbid: int = 0,
    expected_episode_count: int = 0,
    expected_episode_min: int = 0,
    expected_episode_max: int = 0,
    qb_base_url: str = "",
    qb_user: str = "",
    qb_pass: str = "",
    path_aliases: Optional[Dict[str, str]] = None,
    min_seed_days: int = 7,
    required_target_prefix: str = "",
    forbidden_target_prefixes: Optional[Sequence[str]] = None,
    mv3_base_url: str = "",
    mv3_token: str = "",
    mv3_auth_scheme: str = "x-api-key",
    cloud_media_path: str = "",
    cloud_media_folder_id: str = "",
    cloud_media_storage: str = "115-default",
) -> Dict[str, object]:
    aliases = _normalize_aliases(path_aliases or {})
    blockers: List[str] = []
    warnings: List[str] = []
    hlink_check = _hlink_root_check(hlink_root)
    if not hlink_check.get("exists"):
        blockers.append("hlink_root_missing")
    if hlink_check.get("non_video_count"):
        warnings.append("hlink_root_contains_non_video_files")
    hlink_episode_coverage = _single_season_hlink_episode_coverage(
        hlink_root,
        expected_episode_count,
        expected_episode_min,
        expected_episode_max,
    )
    blockers.extend(str(blocker) for blocker in hlink_episode_coverage.get("blockers", []) if blocker)
    warnings.extend(str(warning) for warning in hlink_episode_coverage.get("warnings", []) if warning)

    strm_report = verify_strm_paths(
        title,
        [strm_root],
        expected_episode_count=expected_episode_count,
        expected_episode_min=expected_episode_min,
        expected_episode_max=expected_episode_max,
        required_target_prefix=required_target_prefix,
        forbidden_target_prefixes=forbidden_target_prefixes or [],
    )
    if not strm_report.get("ok"):
        blockers.extend(str(blocker) for blocker in strm_report.get("blockers", []) if blocker)
    warnings.extend(str(warning) for warning in strm_report.get("warnings", []) if warning)

    cloud_media_report: Dict[str, object] = {"skipped": True}
    if cloud_media_path or cloud_media_folder_id:
        if not mv3_base_url or not mv3_token:
            blockers.append("mv3_credentials_required_for_cloud_media_sidecar_verify")
            cloud_media_report = {"skipped": True, "reason": "mv3_credentials_required"}
        else:
            try:
                cloud_media_report = verify_mv3_cloud_media_sidecars(
                    mv3_base_url,
                    mv3_token,
                    path=cloud_media_path,
                    folder_id=cloud_media_folder_id,
                    storage=cloud_media_storage,
                    auth_scheme=mv3_auth_scheme,
                )
            except Exception as exc:  # pragma: no cover - exercised by integration
                cloud_media_report = {"ok": False, "error": f"{type(exc).__name__}:{exc}"}
                blockers.append("cloud_media_sidecar_verify_failed")
            if cloud_media_report and not cloud_media_report.get("ok"):
                blockers.extend(str(blocker) for blocker in cloud_media_report.get("blockers", []) if blocker)
            warnings.extend(str(warning) for warning in cloud_media_report.get("warnings", []) if warning)

    qb_matches: List[Dict[str, object]] = []
    qb_error = ""
    if not qb_base_url:
        blockers.append("qb_base_url_required")
    else:
        try:
            torrents = fetch_qb_evidence(qb_base_url, qb_user, qb_pass)
            fs_series = _filesystem_series_from_hlink(title, hlink_root, hlink_check)
            seen_hashes: Set[str] = set()
            best = match_torrent(fs_series, torrents, aliases)
            if best:
                best_row = _qb_evidence_row(best, hlink_root, aliases)
                qb_matches.append(best_row)
                if best_row.get("hash"):
                    seen_hashes.add(str(best_row.get("hash")))
            candidates = _candidate_torrents_for_inode_check(torrents, fs_series)
            qb_matches.extend(_inode_qb_matches(candidates, hlink_check, aliases, seen_hashes))
            if qb_matches and not _matches_cover_hlink(qb_matches, hlink_check):
                # Title matching can choose the wrong season when the real qB task uses
                # an English release name. Fall back to inode matching across qB roots,
                # then discard title-only matches that do not link to this hlink root.
                qb_matches.extend(_inode_qb_matches(torrents, hlink_check, aliases, seen_hashes))
                qb_matches = _prefer_linked_qb_matches(qb_matches, hlink_check)
        except Exception as exc:  # pragma: no cover - exercised by integration
            qb_error = f"{type(exc).__name__}:{exc}"
            blockers.append("qb_torrent_check_failed")
    qb_hashes = sorted({str(row.get("hash") or "") for row in qb_matches if row.get("hash")})
    if not qb_matches:
        blockers.append("qb_match_required")
    if any(float(row.get("progress") or 0.0) < 0.999 for row in qb_matches):
        blockers.append("qb_torrent_not_complete")
    if any(float(row.get("seed_days") or 0.0) < min_seed_days for row in qb_matches):
        blockers.append("qb_seed_days_below_minimum")

    source_checks = [_source_match_check(row, hlink_check) for row in qb_matches]
    if any(check.get("blocked") for check in source_checks):
        blockers.append("source_root_check_failed")
    hlink_coverage = _hlink_source_coverage(source_checks, hlink_check)
    if qb_matches and hlink_check.get("exists") and not hlink_coverage.get("complete"):
        blockers.append("source_hlink_coverage_incomplete")

    return {
        "mode": "cloud-hlink-cleanup-preview",
        "title": title,
        "expected": {
            "tmdbid": expected_tmdbid,
            "episode_count": expected_episode_count,
            "episode_min": expected_episode_min,
            "episode_max": expected_episode_max,
            "min_seed_days": min_seed_days,
            "required_target_prefix": required_target_prefix,
            "forbidden_target_prefixes": list(forbidden_target_prefixes or []),
            "cloud_media_path": cloud_media_path,
            "cloud_media_folder_id": cloud_media_folder_id,
            "cloud_media_storage": cloud_media_storage,
        },
        "ok": not blockers,
        "ready_for_execute": not blockers,
        "hlink": hlink_check,
        "strm": strm_report,
        "cloud_media": cloud_media_report,
        "qbittorrent": {
            "configured": bool(qb_base_url),
            "error": qb_error,
            "matched_count": len(qb_matches),
            "hashes": qb_hashes,
            "matches": qb_matches,
        },
        "filesystem": {
            "source_roots": source_checks,
            "hlink_coverage": hlink_coverage,
            "hlink_episode_coverage": hlink_episode_coverage,
        },
        "blockers": sorted(set(blockers)),
        "warnings": sorted(set(warnings)),
        "safety": "readonly preview only; no qBittorrent action and no filesystem deletion is performed",
    }


def preview_cloud_hlink_orphan_cleanup(
    title: str,
    hlink_root: str,
    strm_root: str,
    expected_tmdbid: int = 0,
    expected_episode_count: int = 0,
    expected_episode_min: int = 0,
    expected_episode_max: int = 0,
    qb_base_url: str = "",
    qb_user: str = "",
    qb_pass: str = "",
    path_aliases: Optional[Dict[str, str]] = None,
    required_target_prefix: str = "",
    forbidden_target_prefixes: Optional[Sequence[str]] = None,
    mv3_base_url: str = "",
    mv3_token: str = "",
    mv3_auth_scheme: str = "x-api-key",
    cloud_media_path: str = "",
    cloud_media_folder_id: str = "",
    cloud_media_storage: str = "115-default",
) -> Dict[str, object]:
    aliases = _normalize_aliases(path_aliases or {})
    blockers: List[str] = []
    warnings: List[str] = []
    hlink_check = _hlink_root_check(hlink_root)
    if not hlink_check.get("exists"):
        blockers.append("hlink_root_missing")
    if hlink_check.get("non_video_count"):
        warnings.append("hlink_root_contains_non_video_files")
    hlink_episode_coverage = _single_season_hlink_episode_coverage(
        hlink_root,
        expected_episode_count,
        expected_episode_min,
        expected_episode_max,
    )
    blockers.extend(str(blocker) for blocker in hlink_episode_coverage.get("blockers", []) if blocker)
    warnings.extend(str(warning) for warning in hlink_episode_coverage.get("warnings", []) if warning)

    strm_report = verify_strm_paths(
        title,
        [strm_root],
        expected_episode_count=expected_episode_count,
        expected_episode_min=expected_episode_min,
        expected_episode_max=expected_episode_max,
        required_target_prefix=required_target_prefix,
        forbidden_target_prefixes=forbidden_target_prefixes or [],
    )
    if not strm_report.get("ok"):
        blockers.extend(str(blocker) for blocker in strm_report.get("blockers", []) if blocker)
    warnings.extend(str(warning) for warning in strm_report.get("warnings", []) if warning)

    cloud_media_report: Dict[str, object] = {"skipped": True}
    if cloud_media_path or cloud_media_folder_id:
        if not mv3_base_url or not mv3_token:
            blockers.append("mv3_credentials_required_for_cloud_media_sidecar_verify")
            cloud_media_report = {"skipped": True, "reason": "mv3_credentials_required"}
        else:
            try:
                cloud_media_report = verify_mv3_cloud_media_sidecars(
                    mv3_base_url,
                    mv3_token,
                    path=cloud_media_path,
                    folder_id=cloud_media_folder_id,
                    storage=cloud_media_storage,
                    auth_scheme=mv3_auth_scheme,
                )
            except Exception as exc:  # pragma: no cover - exercised by integration
                cloud_media_report = {"ok": False, "error": f"{type(exc).__name__}:{exc}"}
                blockers.append("cloud_media_sidecar_verify_failed")
            if cloud_media_report and not cloud_media_report.get("ok"):
                blockers.extend(str(blocker) for blocker in cloud_media_report.get("blockers", []) if blocker)
            warnings.extend(str(warning) for warning in cloud_media_report.get("warnings", []) if warning)

    qb_matches: List[Dict[str, object]] = []
    qb_error = ""
    qb_scanned_count = 0
    if not qb_base_url:
        blockers.append("qb_base_url_required")
    else:
        try:
            qb_scan = _precise_qb_file_inode_matches(qb_base_url, qb_user, qb_pass, hlink_check, aliases)
            qb_scanned_count = int(qb_scan.get("scanned_count") or 0)
            qb_matches = qb_scan.get("matches", []) if isinstance(qb_scan.get("matches"), list) else []
        except Exception as exc:  # pragma: no cover - exercised by integration
            qb_error = f"{type(exc).__name__}:{exc}"
            blockers.append("qb_torrent_check_failed")
    if qb_matches:
        blockers.append("qb_linked_torrent_present")

    source_checks = [_precise_qb_source_check(row) for row in qb_matches]
    hlink_coverage = _hlink_source_coverage(source_checks, hlink_check)

    return {
        "mode": "cloud-hlink-orphan-cleanup-preview",
        "title": title,
        "expected": {
            "tmdbid": expected_tmdbid,
            "episode_count": expected_episode_count,
            "episode_min": expected_episode_min,
            "episode_max": expected_episode_max,
            "required_target_prefix": required_target_prefix,
            "forbidden_target_prefixes": list(forbidden_target_prefixes or []),
            "cloud_media_path": cloud_media_path,
            "cloud_media_folder_id": cloud_media_folder_id,
            "cloud_media_storage": cloud_media_storage,
        },
        "ok": not blockers,
        "ready_for_execute": not blockers,
        "hlink": hlink_check,
        "strm": strm_report,
        "cloud_media": cloud_media_report,
        "qbittorrent": {
            "configured": bool(qb_base_url),
            "error": qb_error,
            "scanned_count": qb_scanned_count,
            "linked_count": len(qb_matches),
            "hashes": sorted({str(row.get("hash") or "") for row in qb_matches if row.get("hash")}),
            "matches": qb_matches,
        },
        "filesystem": {
            "source_roots": source_checks,
            "hlink_coverage": hlink_coverage,
            "hlink_episode_coverage": hlink_episode_coverage,
        },
        "blockers": sorted(set(blockers)),
        "warnings": sorted(set(warnings)),
        "safety": "readonly preview only; verifies STRM replacement and scans qBittorrent's per-torrent file lists by inode before allowing hlink-only cleanup",
    }


def preview_cloud_hlink_orphan_multiseason_cleanup(
    title: str,
    hlink_root: str,
    season_specs: Sequence[Dict[str, object]],
    expected_tmdbid: int = 0,
    qb_base_url: str = "",
    qb_user: str = "",
    qb_pass: str = "",
    path_aliases: Optional[Dict[str, str]] = None,
    required_target_prefix: str = "",
    forbidden_target_prefixes: Optional[Sequence[str]] = None,
    mv3_base_url: str = "",
    mv3_token: str = "",
    mv3_auth_scheme: str = "x-api-key",
    cloud_media_path: str = "",
    cloud_media_folder_id: str = "",
    cloud_media_storage: str = "115-default",
) -> Dict[str, object]:
    aliases = _normalize_aliases(path_aliases or {})
    blockers: List[str] = []
    warnings: List[str] = []
    specs, spec_blockers = _normalize_multiseason_specs(season_specs)
    blockers.extend(spec_blockers)
    if not specs:
        blockers.append("season_spec_required")

    hlink_check = _hlink_root_check(hlink_root)
    if not hlink_check.get("exists"):
        blockers.append("hlink_root_missing")
    if hlink_check.get("non_video_count"):
        warnings.append("hlink_root_contains_non_video_files")

    hlink_episodes = _hlink_episode_map(hlink_root)
    if hlink_episodes.get("unmatched_count"):
        blockers.append("hlink_episode_signal_missing")
    if hlink_episodes.get("duplicate_episode_pairs"):
        warnings.append("hlink_duplicate_episode_files")

    specs_by_season = {int(spec.get("season") or 0): spec for spec in specs}
    strm_seasons: List[Dict[str, object]] = []
    strm_episode_sets: Dict[int, Set[int]] = {}
    for spec in specs:
        season = int(spec.get("season") or 0)
        expected_episodes = [int(item) for item in spec.get("expected_episodes", []) if int(item) > 0] if isinstance(spec.get("expected_episodes"), list) else []
        verify_count = 0 if expected_episodes else int(spec.get("expected_episode_count") or 0)
        verify_min = 0 if expected_episodes else int(spec.get("expected_episode_min") or 0)
        verify_max = 0 if expected_episodes else int(spec.get("expected_episode_max") or 0)
        strm_report = verify_strm_paths(
            title,
            [str(spec.get("strm_root") or "")],
            expected_episode_count=verify_count,
            expected_episode_min=verify_min,
            expected_episode_max=verify_max,
            required_target_prefix=required_target_prefix,
            forbidden_target_prefixes=forbidden_target_prefixes or [],
        )
        combined = strm_report.get("strm", {}).get("combined", {}) if isinstance(strm_report.get("strm"), dict) else {}
        strm_episodes = sorted({int(item) for item in combined.get("episodes", []) if isinstance(item, int) and int(item) > 0}) if isinstance(combined.get("episodes"), list) else []
        strm_episode_sets[season] = set(strm_episodes)
        missing_expected = [episode for episode in expected_episodes if episode not in strm_episode_sets[season]]
        if missing_expected:
            blockers.append("strm_expected_episodes_missing")
        if not strm_report.get("ok"):
            blockers.extend(str(blocker) for blocker in strm_report.get("blockers", []) if blocker)
        warnings.extend(str(warning) for warning in strm_report.get("warnings", []) if warning)
        strm_seasons.append(
            {
                "season": season,
                "strm_root": str(spec.get("strm_root") or ""),
                "expected_episode_count": int(spec.get("expected_episode_count") or 0),
                "expected_episode_min": int(spec.get("expected_episode_min") or 0),
                "expected_episode_max": int(spec.get("expected_episode_max") or 0),
                "expected_episodes": expected_episodes,
                "missing_expected_episodes": missing_expected,
                "episodes": strm_episodes,
                "report": strm_report,
            }
        )

    hlink_missing_in_strm: List[Dict[str, object]] = []
    hlink_season_not_covered: List[int] = []
    for season_row in hlink_episodes.get("seasons", []) if isinstance(hlink_episodes.get("seasons"), list) else []:
        if not isinstance(season_row, dict):
            continue
        season = int(season_row.get("season") or 0)
        episodes = [int(item) for item in season_row.get("episodes", []) if int(item) > 0] if isinstance(season_row.get("episodes"), list) else []
        if season not in specs_by_season:
            hlink_season_not_covered.append(season)
            continue
        missing = [episode for episode in episodes if episode not in strm_episode_sets.get(season, set())]
        if missing:
            hlink_missing_in_strm.append({"season": season, "episodes": missing})
    if hlink_season_not_covered:
        blockers.append("hlink_season_not_covered_by_strm_specs")
    if hlink_missing_in_strm:
        blockers.append("strm_missing_hlink_episodes")

    cloud_media_report: Dict[str, object] = {"skipped": True}
    if cloud_media_path or cloud_media_folder_id:
        if not mv3_base_url or not mv3_token:
            blockers.append("mv3_credentials_required_for_cloud_media_sidecar_verify")
            cloud_media_report = {"skipped": True, "reason": "mv3_credentials_required"}
        else:
            try:
                cloud_media_report = verify_mv3_cloud_media_sidecars(
                    mv3_base_url,
                    mv3_token,
                    path=cloud_media_path,
                    folder_id=cloud_media_folder_id,
                    storage=cloud_media_storage,
                    auth_scheme=mv3_auth_scheme,
                )
            except Exception as exc:  # pragma: no cover - exercised by integration
                cloud_media_report = {"ok": False, "error": f"{type(exc).__name__}:{exc}"}
                blockers.append("cloud_media_sidecar_verify_failed")
            if cloud_media_report and not cloud_media_report.get("ok"):
                blockers.extend(str(blocker) for blocker in cloud_media_report.get("blockers", []) if blocker)
            warnings.extend(str(warning) for warning in cloud_media_report.get("warnings", []) if warning)

    qb_matches: List[Dict[str, object]] = []
    qb_error = ""
    qb_scanned_count = 0
    if not qb_base_url:
        blockers.append("qb_base_url_required")
    else:
        try:
            qb_scan = _precise_qb_file_inode_matches(qb_base_url, qb_user, qb_pass, hlink_check, aliases)
            qb_scanned_count = int(qb_scan.get("scanned_count") or 0)
            qb_matches = qb_scan.get("matches", []) if isinstance(qb_scan.get("matches"), list) else []
        except Exception as exc:  # pragma: no cover - exercised by integration
            qb_error = f"{type(exc).__name__}:{exc}"
            blockers.append("qb_torrent_check_failed")
    if qb_matches:
        blockers.append("qb_linked_torrent_present")

    source_checks = [_precise_qb_source_check(row) for row in qb_matches]
    hlink_coverage = _hlink_source_coverage(source_checks, hlink_check)
    hlink_strm_coverage = {
        "complete": not hlink_missing_in_strm and not hlink_season_not_covered and not hlink_episodes.get("unmatched_count"),
        "missing": hlink_missing_in_strm,
        "uncovered_seasons": sorted(set(hlink_season_not_covered)),
    }

    return {
        "mode": "cloud-hlink-orphan-multiseason-cleanup-preview",
        "title": title,
        "expected": {
            "tmdbid": expected_tmdbid,
            "seasons": specs,
            "required_target_prefix": required_target_prefix,
            "forbidden_target_prefixes": list(forbidden_target_prefixes or []),
            "cloud_media_path": cloud_media_path,
            "cloud_media_folder_id": cloud_media_folder_id,
            "cloud_media_storage": cloud_media_storage,
        },
        "ok": not blockers,
        "ready_for_execute": not blockers,
        "hlink": hlink_check,
        "hlink_episodes": hlink_episodes,
        "strm_seasons": strm_seasons,
        "cloud_media": cloud_media_report,
        "qbittorrent": {
            "configured": bool(qb_base_url),
            "error": qb_error,
            "scanned_count": qb_scanned_count,
            "linked_count": len(qb_matches),
            "hashes": sorted({str(row.get("hash") or "") for row in qb_matches if row.get("hash")}),
            "matches": qb_matches,
        },
        "filesystem": {
            "source_roots": source_checks,
            "hlink_coverage": hlink_coverage,
            "hlink_strm_coverage": hlink_strm_coverage,
        },
        "blockers": sorted(set(blockers)),
        "warnings": sorted(set(warnings)),
        "safety": "readonly multiseason hlink-only preview; verifies each STRM season, checks every local hlink episode is covered by STRM, confirms cloud media has no metadata sidecars, and scans qBittorrent file lists by inode before allowing one explicit hlink root cleanup",
    }


def preview_cloud_hlink_source_multiseason_cleanup(
    title: str,
    source_root: str,
    hlink_root: str,
    season_specs: Sequence[Dict[str, object]],
    expected_qb_hashes: Sequence[str],
    expected_tmdbid: int = 0,
    qb_base_url: str = "",
    qb_user: str = "",
    qb_pass: str = "",
    path_aliases: Optional[Dict[str, str]] = None,
    min_seed_days: int = 7,
    required_target_prefix: str = "",
    forbidden_target_prefixes: Optional[Sequence[str]] = None,
    mv3_base_url: str = "",
    mv3_token: str = "",
    mv3_auth_scheme: str = "x-api-key",
    cloud_media_path: str = "",
    cloud_media_folder_id: str = "",
    cloud_media_storage: str = "115-default",
    timeout: int = 20,
) -> Dict[str, object]:
    aliases = _normalize_aliases(path_aliases or {})
    blockers: List[str] = []
    warnings: List[str] = []
    hashes = _normalize_full_hashes(expected_qb_hashes)
    specs, spec_blockers = _normalize_hlink_source_multiseason_specs(season_specs, required_target_prefix)
    blockers.extend(spec_blockers)
    if not hashes:
        blockers.append("expected_qb_hash_required")
    if any(not FULL_HASH_PATTERN.match(hash_value) for hash_value in hashes):
        blockers.append("expected_qb_hash_must_be_full")
    if not source_root:
        blockers.append("source_root_required")
    if not hlink_root:
        blockers.append("hlink_root_required")
    if not specs:
        blockers.append("season_spec_required")

    source_check = _source_root_check(source_root)
    hlink_check = _hlink_root_check(hlink_root)
    if not source_check.get("exists"):
        blockers.append("source_root_missing")
    if source_check.get("exists") and not source_check.get("narrow"):
        blockers.append("source_root_not_narrow")
    if not hlink_check.get("exists"):
        blockers.append("hlink_root_missing")
    if source_check.get("non_video_count"):
        warnings.append("source_root_contains_non_video_files")
    if hlink_check.get("non_video_count"):
        warnings.append("hlink_root_contains_non_video_files")

    hlink_episodes = _hlink_episode_map(hlink_root)
    if hlink_episodes.get("unmatched_count"):
        blockers.append("hlink_episode_signal_missing")
    if hlink_episodes.get("duplicate_episode_pairs"):
        warnings.append("hlink_duplicate_episode_files")

    strm_seasons: List[Dict[str, object]] = []
    strm_episode_sets: Dict[int, Set[int]] = {}
    for spec in specs:
        season = int(spec.get("season") or 0)
        expected_episodes = _int_list(spec.get("expected_episodes") if isinstance(spec.get("expected_episodes"), list) else [])
        verify_count = int(spec.get("expected_episode_count") or 0)
        verify_min = int(spec.get("expected_episode_min") or 0)
        verify_max = int(spec.get("expected_episode_max") or 0)
        target_prefix = str(spec.get("required_target_prefix") or required_target_prefix or "")
        strm_report = verify_strm_paths(
            title,
            [str(spec.get("strm_root") or "")],
            expected_episode_count=verify_count,
            expected_episode_min=verify_min,
            expected_episode_max=verify_max,
            required_target_prefix=target_prefix,
            forbidden_target_prefixes=forbidden_target_prefixes or [],
        )
        combined = strm_report.get("strm", {}).get("combined", {}) if isinstance(strm_report.get("strm"), dict) else {}
        strm_episodes = _int_list(combined.get("episodes") if isinstance(combined.get("episodes"), list) else [])
        strm_episode_sets[season] = set(strm_episodes)
        missing_expected = [episode for episode in expected_episodes if episode not in strm_episode_sets[season]]
        if missing_expected:
            blockers.append("strm_expected_episodes_missing")
        if not strm_report.get("ok"):
            blockers.extend(str(blocker) for blocker in strm_report.get("blockers", []) if blocker)
        warnings.extend(str(warning) for warning in strm_report.get("warnings", []) if warning)
        strm_seasons.append(
            {
                "season": season,
                "strm_root": str(spec.get("strm_root") or ""),
                "required_target_prefix": target_prefix,
                "expected_episode_count": verify_count,
                "expected_episode_min": verify_min,
                "expected_episode_max": verify_max,
                "expected_episodes": expected_episodes,
                "missing_expected_episodes": missing_expected,
                "episodes": strm_episodes,
                "source_paths": list(spec.get("source_paths") if isinstance(spec.get("source_paths"), list) else []),
                "report": strm_report,
            }
        )

    specs_by_season = {int(spec.get("season") or 0): spec for spec in specs}
    hlink_missing_in_strm: List[Dict[str, object]] = []
    hlink_season_not_covered: List[int] = []
    for season_row in hlink_episodes.get("seasons", []) if isinstance(hlink_episodes.get("seasons"), list) else []:
        if not isinstance(season_row, dict):
            continue
        season = int(season_row.get("season") or 0)
        episodes = _int_list(season_row.get("episodes") if isinstance(season_row.get("episodes"), list) else [])
        if season not in specs_by_season:
            hlink_season_not_covered.append(season)
            continue
        missing = [episode for episode in episodes if episode not in strm_episode_sets.get(season, set())]
        if missing:
            hlink_missing_in_strm.append({"season": season, "episodes": missing})
    if hlink_season_not_covered:
        blockers.append("hlink_season_not_covered_by_strm_specs")
    if hlink_missing_in_strm:
        blockers.append("strm_missing_hlink_episodes")

    explicit_source = _explicit_source_path_checks(specs, source_root)
    blockers.extend(str(blocker) for blocker in explicit_source.get("blockers", []) if blocker)
    warnings.extend(str(warning) for warning in explicit_source.get("warnings", []) if warning)
    hlink_seasons = {
        int(row.get("season") or 0)
        for row in (hlink_episodes.get("seasons") if isinstance(hlink_episodes.get("seasons"), list) else [])
        if isinstance(row, dict)
    }
    for spec in specs:
        season = int(spec.get("season") or 0)
        source_paths = spec.get("source_paths") if isinstance(spec.get("source_paths"), list) else []
        if season not in hlink_seasons and int(spec.get("expected_episode_count") or 0) and len(source_paths) != int(spec.get("expected_episode_count") or 0):
            blockers.append("season_explicit_source_path_count_mismatch")

    source_coverage = _source_video_coverage(source_check, hlink_check, explicit_source)
    if not source_coverage.get("complete"):
        blockers.append("source_videos_not_covered_by_hlink_or_explicit_season_sources")
    if not source_coverage.get("hlink_complete"):
        blockers.append("hlink_videos_not_linked_to_source_root")

    cloud_media_report: Dict[str, object] = {"skipped": True}
    if cloud_media_path or cloud_media_folder_id:
        if not mv3_base_url or not mv3_token:
            blockers.append("mv3_credentials_required_for_cloud_media_sidecar_verify")
            cloud_media_report = {"skipped": True, "reason": "mv3_credentials_required"}
        else:
            try:
                cloud_media_report = verify_mv3_cloud_media_sidecars(
                    mv3_base_url,
                    mv3_token,
                    path=cloud_media_path,
                    folder_id=cloud_media_folder_id,
                    storage=cloud_media_storage,
                    auth_scheme=mv3_auth_scheme,
                )
            except Exception as exc:  # pragma: no cover - exercised by integration
                cloud_media_report = {"ok": False, "error": f"{type(exc).__name__}:{exc}"}
                blockers.append("cloud_media_sidecar_verify_failed")
            if cloud_media_report and not cloud_media_report.get("ok"):
                blockers.extend(str(blocker) for blocker in cloud_media_report.get("blockers", []) if blocker)
            warnings.extend(str(warning) for warning in cloud_media_report.get("warnings", []) if warning)

    qb_report = _qb_expected_hash_source_check(
        qb_base_url,
        qb_user,
        qb_pass,
        hashes,
        source_root,
        aliases,
        min_seed_days=min_seed_days,
        timeout=timeout,
    )
    if qb_report.get("error"):
        blockers.append("qb_torrent_check_failed")
    blockers.extend(str(blocker) for blocker in qb_report.get("blockers", []) if blocker)
    warnings.extend(str(warning) for warning in qb_report.get("warnings", []) if warning)
    qb_inodes = set(qb_report.get("video_inodes", []) if isinstance(qb_report.get("video_inodes"), list) else [])
    source_inodes = set(source_coverage.get("source_video_inodes", []) if isinstance(source_coverage.get("source_video_inodes"), list) else [])
    if source_inodes and not qb_inodes:
        blockers.append("qb_source_video_inode_set_missing")
    elif source_inodes and qb_inodes and source_inodes != qb_inodes:
        blockers.append("qb_source_video_inode_set_mismatch")

    unique_blockers = sorted(set(blockers))
    unique_warnings = sorted(set(warnings))
    return {
        "mode": "cloud-hlink-source-multiseason-cleanup-preview",
        "title": title,
        "ok": not unique_blockers,
        "ready_for_execute": not unique_blockers,
        "expected": {
            "tmdbid": expected_tmdbid,
            "qb_hashes": hashes,
            "source_root": source_root.rstrip("/"),
            "hlink_root": hlink_root.rstrip("/"),
            "seasons": specs,
            "min_seed_days": min_seed_days,
            "required_target_prefix": required_target_prefix,
            "forbidden_target_prefixes": list(forbidden_target_prefixes or []),
            "cloud_media_path": cloud_media_path,
            "cloud_media_folder_id": cloud_media_folder_id,
            "cloud_media_storage": cloud_media_storage,
        },
        "source": source_check,
        "hlink": hlink_check,
        "hlink_episodes": hlink_episodes,
        "strm_seasons": strm_seasons,
        "explicit_source": explicit_source,
        "source_coverage": source_coverage,
        "cloud_media": cloud_media_report,
        "qbittorrent": qb_report,
        "filesystem": {
            "source_roots": [
                {
                    "path": source_check.get("path", ""),
                    "exists": source_check.get("exists", False),
                    "video_count": source_check.get("video_count", 0),
                    "covered_video_count": source_coverage.get("covered_source_video_count", 0),
                    "missing_covered_video_count": source_coverage.get("missing_source_video_count", 0),
                    "missing_source_video_sample": source_coverage.get("missing_source_video_sample", []),
                }
            ],
            "hlink_coverage": {
                "complete": source_coverage.get("hlink_complete", False),
                "hlink_video_count": hlink_check.get("video_count", 0),
                "linked_hlink_video_count": source_coverage.get("linked_hlink_video_count", 0),
                "missing_hlink_video_sample": source_coverage.get("missing_hlink_video_sample", []),
            },
        },
        "blockers": unique_blockers,
        "warnings": unique_warnings,
        "safety": (
            "readonly multiseason qB+hlink/source preview; verifies explicit qB hashes, one narrow source root, "
            "one explicit hlink root, every source video inode covered by hlink hardlinks or explicit season source "
            "paths, per-season STRM target prefixes, and cloud sidecar absence before allowing cleanup"
        ),
    }


def preview_cloud_source_residual_cleanup(
    title: str,
    source_root: str,
    season_specs: Sequence[Dict[str, object]],
    expected_absent_qb_hashes: Sequence[str],
    expected_tmdbid: int = 0,
    qb_base_url: str = "",
    qb_user: str = "",
    qb_pass: str = "",
    path_aliases: Optional[Dict[str, str]] = None,
    required_target_prefix: str = "",
    forbidden_target_prefixes: Optional[Sequence[str]] = None,
    mv3_base_url: str = "",
    mv3_token: str = "",
    mv3_auth_scheme: str = "x-api-key",
    cloud_media_path: str = "",
    cloud_media_folder_id: str = "",
    cloud_media_storage: str = "115-default",
    timeout: int = 20,
) -> Dict[str, object]:
    blockers: List[str] = []
    warnings: List[str] = []
    hashes = _normalize_full_hashes(expected_absent_qb_hashes)
    specs, spec_blockers = _normalize_hlink_source_multiseason_specs(season_specs, required_target_prefix)
    blockers.extend(spec_blockers)
    if not hashes:
        blockers.append("expected_absent_qb_hash_required")
    if any(not FULL_HASH_PATTERN.match(hash_value) for hash_value in hashes):
        blockers.append("expected_absent_qb_hash_must_be_full")
    if not source_root:
        blockers.append("source_root_required")
    if not specs:
        blockers.append("season_spec_required")

    source_check = _source_root_check(source_root)
    if not source_check.get("exists"):
        blockers.append("source_root_missing")
    if source_check.get("exists") and not source_check.get("narrow"):
        blockers.append("source_root_not_narrow")
    if source_check.get("non_video_count"):
        warnings.append("source_root_contains_non_video_files")

    strm_seasons: List[Dict[str, object]] = []
    for spec in specs:
        target_prefix = str(spec.get("required_target_prefix") or required_target_prefix or "")
        strm_report = verify_strm_paths(
            title,
            [str(spec.get("strm_root") or "")],
            expected_episode_count=int(spec.get("expected_episode_count") or 0),
            expected_episode_min=int(spec.get("expected_episode_min") or 0),
            expected_episode_max=int(spec.get("expected_episode_max") or 0),
            required_target_prefix=target_prefix,
            forbidden_target_prefixes=forbidden_target_prefixes or [],
        )
        combined = strm_report.get("strm", {}).get("combined", {}) if isinstance(strm_report.get("strm"), dict) else {}
        strm_episodes = _int_list(combined.get("episodes") if isinstance(combined.get("episodes"), list) else [])
        expected_episodes = _int_list(spec.get("expected_episodes") if isinstance(spec.get("expected_episodes"), list) else [])
        missing_expected = [episode for episode in expected_episodes if episode not in set(strm_episodes)]
        if missing_expected:
            blockers.append("strm_expected_episodes_missing")
        if not strm_report.get("ok"):
            blockers.extend(str(blocker) for blocker in strm_report.get("blockers", []) if blocker)
        warnings.extend(str(warning) for warning in strm_report.get("warnings", []) if warning)
        strm_seasons.append(
            {
                "season": int(spec.get("season") or 0),
                "strm_root": str(spec.get("strm_root") or ""),
                "required_target_prefix": target_prefix,
                "expected_episode_count": int(spec.get("expected_episode_count") or 0),
                "expected_episode_min": int(spec.get("expected_episode_min") or 0),
                "expected_episode_max": int(spec.get("expected_episode_max") or 0),
                "expected_episodes": expected_episodes,
                "missing_expected_episodes": missing_expected,
                "episodes": strm_episodes,
                "source_paths": list(spec.get("source_paths") if isinstance(spec.get("source_paths"), list) else []),
                "report": strm_report,
            }
        )

    explicit_source = _explicit_source_path_checks(specs, source_root)
    blockers.extend(str(blocker) for blocker in explicit_source.get("blockers", []) if blocker)
    warnings.extend(str(warning) for warning in explicit_source.get("warnings", []) if warning)
    source_inodes = {
        _inode_key(int(row.get("device") or 0), int(row.get("inode") or 0))
        for row in (source_check.get("inodes") if isinstance(source_check.get("inodes"), list) else [])
        if isinstance(row, dict)
    }
    explicit_inodes = set(explicit_source.get("inodes") if isinstance(explicit_source.get("inodes"), list) else [])
    missing_explicit = sorted(source_inodes - explicit_inodes)
    unexpected_explicit = sorted(explicit_inodes - source_inodes)
    if source_inodes and not explicit_inodes:
        blockers.append("source_residual_paths_required")
    if missing_explicit or unexpected_explicit:
        blockers.append("source_residual_video_set_mismatch")

    cloud_media_report: Dict[str, object] = {"skipped": True}
    if cloud_media_path or cloud_media_folder_id:
        if not mv3_base_url or not mv3_token:
            blockers.append("mv3_credentials_required_for_cloud_media_sidecar_verify")
            cloud_media_report = {"skipped": True, "reason": "mv3_credentials_required"}
        else:
            try:
                cloud_media_report = verify_mv3_cloud_media_sidecars(
                    mv3_base_url,
                    mv3_token,
                    path=cloud_media_path,
                    folder_id=cloud_media_folder_id,
                    storage=cloud_media_storage,
                    auth_scheme=mv3_auth_scheme,
                )
            except Exception as exc:  # pragma: no cover - exercised by integration
                cloud_media_report = {"ok": False, "error": f"{type(exc).__name__}:{exc}"}
                blockers.append("cloud_media_sidecar_verify_failed")
            if cloud_media_report and not cloud_media_report.get("ok"):
                blockers.extend(str(blocker) for blocker in cloud_media_report.get("blockers", []) if blocker)
            warnings.extend(str(warning) for warning in cloud_media_report.get("warnings", []) if warning)

    qb_absence = _qb_expected_hash_absence_check(qb_base_url, qb_user, qb_pass, hashes, timeout=timeout)
    blockers.extend(str(blocker) for blocker in qb_absence.get("blockers", []) if blocker)
    warnings.extend(str(warning) for warning in qb_absence.get("warnings", []) if warning)

    unique_blockers = sorted(set(blockers))
    unique_warnings = sorted(set(warnings))
    return {
        "mode": "cloud-source-residual-cleanup-preview",
        "title": title,
        "ok": not unique_blockers,
        "ready_for_execute": not unique_blockers,
        "expected": {
            "tmdbid": expected_tmdbid,
            "absent_qb_hashes": hashes,
            "source_root": source_root.rstrip("/"),
            "seasons": specs,
            "required_target_prefix": required_target_prefix,
            "forbidden_target_prefixes": list(forbidden_target_prefixes or []),
            "cloud_media_path": cloud_media_path,
            "cloud_media_folder_id": cloud_media_folder_id,
            "cloud_media_storage": cloud_media_storage,
        },
        "source": source_check,
        "strm_seasons": strm_seasons,
        "explicit_source": explicit_source,
        "source_residual_coverage": {
            "complete": bool(source_inodes) and not missing_explicit and not unexpected_explicit,
            "source_video_count": len(source_inodes),
            "explicit_source_video_count": len(explicit_inodes),
            "missing_explicit_inodes": missing_explicit,
            "unexpected_explicit_inodes": unexpected_explicit,
        },
        "cloud_media": cloud_media_report,
        "qbittorrent": qb_absence,
        "blockers": unique_blockers,
        "warnings": unique_warnings,
        "safety": (
            "readonly residual source cleanup preview; requires explicit absent full qB hashes, one narrow source "
            "root whose remaining videos exactly match explicit source paths, complete STRM seasons with target "
            "prefix checks, and cloud sidecar absence before cleanup"
        ),
    }


def preview_cloud_source_orphan_cleanup(
    title: str,
    source_root: str,
    strm_root: str,
    expected_tmdbid: int = 0,
    expected_episode_count: int = 0,
    expected_episode_min: int = 0,
    expected_episode_max: int = 0,
    qb_base_url: str = "",
    qb_user: str = "",
    qb_pass: str = "",
    path_aliases: Optional[Dict[str, str]] = None,
    required_target_prefix: str = "",
    forbidden_target_prefixes: Optional[Sequence[str]] = None,
    mv3_base_url: str = "",
    mv3_token: str = "",
    mv3_auth_scheme: str = "x-api-key",
    cloud_media_path: str = "",
    cloud_media_folder_id: str = "",
    cloud_media_storage: str = "115-default",
) -> Dict[str, object]:
    aliases = _normalize_aliases(path_aliases or {})
    blockers: List[str] = []
    warnings: List[str] = []
    source_check = _source_root_check(source_root)
    if not source_check.get("exists"):
        blockers.append("source_root_missing")
    if source_check.get("non_video_count"):
        warnings.append("source_root_contains_non_video_files")
    if source_check.get("video_count") != expected_episode_count and expected_episode_count:
        blockers.append("source_video_count_mismatch")
    if source_check.get("exists") and not source_check.get("narrow"):
        blockers.append("source_root_not_narrow")
    if expected_episode_count and int(source_check.get("video_count") or 0) > 0:
        expected_episodes = set(range(expected_episode_min, expected_episode_max + 1))
        source_episodes = {int(item) for item in source_check.get("episodes", []) if int(item) > 0} if isinstance(source_check.get("episodes"), list) else set()
        if not source_episodes:
            blockers.append("source_episode_signal_missing")
        elif source_episodes != expected_episodes:
            blockers.append("source_episode_set_mismatch")

    strm_report = verify_strm_paths(
        title,
        [strm_root],
        expected_episode_count=expected_episode_count,
        expected_episode_min=expected_episode_min,
        expected_episode_max=expected_episode_max,
        required_target_prefix=required_target_prefix,
        forbidden_target_prefixes=forbidden_target_prefixes or [],
    )
    if not strm_report.get("ok"):
        blockers.extend(str(blocker) for blocker in strm_report.get("blockers", []) if blocker)
    warnings.extend(str(warning) for warning in strm_report.get("warnings", []) if warning)

    cloud_media_report: Dict[str, object] = {"skipped": True}
    if cloud_media_path or cloud_media_folder_id:
        if not mv3_base_url or not mv3_token:
            blockers.append("mv3_credentials_required_for_cloud_media_sidecar_verify")
            cloud_media_report = {"skipped": True, "reason": "mv3_credentials_required"}
        else:
            try:
                cloud_media_report = verify_mv3_cloud_media_sidecars(
                    mv3_base_url,
                    mv3_token,
                    path=cloud_media_path,
                    folder_id=cloud_media_folder_id,
                    storage=cloud_media_storage,
                    auth_scheme=mv3_auth_scheme,
                )
            except Exception as exc:  # pragma: no cover - exercised by integration
                cloud_media_report = {"ok": False, "error": f"{type(exc).__name__}:{exc}"}
                blockers.append("cloud_media_sidecar_verify_failed")
            if cloud_media_report and not cloud_media_report.get("ok"):
                blockers.extend(str(blocker) for blocker in cloud_media_report.get("blockers", []) if blocker)
            warnings.extend(str(warning) for warning in cloud_media_report.get("warnings", []) if warning)

    inode_matches: List[Dict[str, object]] = []
    path_matches: List[Dict[str, object]] = []
    qb_error = ""
    qb_scanned_count = 0
    if not qb_base_url:
        blockers.append("qb_base_url_required")
    else:
        try:
            qb_scan = _precise_qb_file_inode_matches(qb_base_url, qb_user, qb_pass, source_check, aliases)
            qb_scanned_count = int(qb_scan.get("scanned_count") or 0)
            inode_matches = qb_scan.get("matches", []) if isinstance(qb_scan.get("matches"), list) else []
            path_scan = _qb_source_path_matches(qb_base_url, qb_user, qb_pass, source_root, aliases)
            qb_scanned_count = max(qb_scanned_count, int(path_scan.get("scanned_count") or 0))
            path_matches = path_scan.get("matches", []) if isinstance(path_scan.get("matches"), list) else []
        except Exception as exc:  # pragma: no cover - exercised by integration
            qb_error = f"{type(exc).__name__}:{exc}"
            blockers.append("qb_torrent_check_failed")
    qb_matches = _merge_qb_match_rows(inode_matches + path_matches)
    if qb_matches:
        blockers.append("qb_linked_torrent_present")

    return {
        "mode": "cloud-source-orphan-cleanup-preview",
        "title": title,
        "expected": {
            "tmdbid": expected_tmdbid,
            "episode_count": expected_episode_count,
            "episode_min": expected_episode_min,
            "episode_max": expected_episode_max,
            "required_target_prefix": required_target_prefix,
            "forbidden_target_prefixes": list(forbidden_target_prefixes or []),
            "cloud_media_path": cloud_media_path,
            "cloud_media_folder_id": cloud_media_folder_id,
            "cloud_media_storage": cloud_media_storage,
        },
        "ok": not blockers,
        "ready_for_execute": not blockers,
        "source": source_check,
        "strm": strm_report,
        "cloud_media": cloud_media_report,
        "qbittorrent": {
            "configured": bool(qb_base_url),
            "error": qb_error,
            "scanned_count": qb_scanned_count,
            "linked_count": len(qb_matches),
            "hashes": sorted({str(row.get("hash") or "") for row in qb_matches if row.get("hash")}),
            "matches": qb_matches,
        },
        "blockers": sorted(set(blockers)),
        "warnings": sorted(set(warnings)),
        "safety": "readonly preview only; verifies STRM replacement, checks cloud media has no metadata sidecars, and scans qBittorrent before allowing one explicit orphan source root cleanup",
    }


def preview_cloud_source_orphan_multiroot_cleanup(
    title: str,
    source_roots: Sequence[str],
    strm_root: str,
    expected_tmdbid: int = 0,
    expected_episode_count: int = 0,
    expected_episode_min: int = 0,
    expected_episode_max: int = 0,
    hlink_roots: Optional[Sequence[str]] = None,
    qb_base_url: str = "",
    qb_user: str = "",
    qb_pass: str = "",
    path_aliases: Optional[Dict[str, str]] = None,
    required_target_prefix: str = "",
    forbidden_target_prefixes: Optional[Sequence[str]] = None,
    mv3_base_url: str = "",
    mv3_token: str = "",
    mv3_auth_scheme: str = "x-api-key",
    cloud_media_path: str = "",
    cloud_media_folder_id: str = "",
    cloud_media_storage: str = "115-default",
) -> Dict[str, object]:
    aliases = _normalize_aliases(path_aliases or {})
    blockers: List[str] = []
    warnings: List[str] = []
    clean_source_roots = _unique_paths(source_roots)
    clean_hlink_roots = _unique_paths(hlink_roots or [])
    if not clean_source_roots:
        blockers.append("source_root_required")

    source_checks = [_source_root_check(path) for path in clean_source_roots]
    if any(not item.get("exists") for item in source_checks):
        blockers.append("source_root_missing")
    if any(item.get("exists") and not item.get("narrow") for item in source_checks):
        blockers.append("source_root_not_narrow")
    if any(item.get("non_video_count") for item in source_checks):
        warnings.append("source_root_contains_non_video_files")

    source_video_count = sum(int(item.get("video_count") or 0) for item in source_checks)
    if expected_episode_count and source_video_count != expected_episode_count:
        blockers.append("source_video_count_mismatch")
    source_episode_rows = [
        int(episode)
        for item in source_checks
        for episode in (item.get("episodes", []) if isinstance(item.get("episodes"), list) else [])
        if int(episode) > 0
    ]
    if expected_episode_count and source_video_count > 0:
        expected_episodes = set(range(expected_episode_min, expected_episode_max + 1))
        source_episodes = set(source_episode_rows)
        if not source_episodes:
            blockers.append("source_episode_signal_missing")
        elif source_episodes != expected_episodes:
            blockers.append("source_episode_set_mismatch")
        if len(source_episode_rows) != len(source_episodes):
            blockers.append("source_duplicate_episode_files")

    hlink_checks = [_hlink_root_check(path) for path in clean_hlink_roots]
    if any(item.get("exists") for item in hlink_checks):
        blockers.append("hlink_root_still_exists")

    strm_report = verify_strm_paths(
        title,
        [strm_root],
        expected_episode_count=expected_episode_count,
        expected_episode_min=expected_episode_min,
        expected_episode_max=expected_episode_max,
        required_target_prefix=required_target_prefix,
        forbidden_target_prefixes=forbidden_target_prefixes or [],
    )
    if not strm_report.get("ok"):
        blockers.extend(str(blocker) for blocker in strm_report.get("blockers", []) if blocker)
    warnings.extend(str(warning) for warning in strm_report.get("warnings", []) if warning)

    cloud_media_report: Dict[str, object] = {"skipped": True}
    if cloud_media_path or cloud_media_folder_id:
        if not mv3_base_url or not mv3_token:
            blockers.append("mv3_credentials_required_for_cloud_media_sidecar_verify")
            cloud_media_report = {"skipped": True, "reason": "mv3_credentials_required"}
        else:
            try:
                cloud_media_report = verify_mv3_cloud_media_sidecars(
                    mv3_base_url,
                    mv3_token,
                    path=cloud_media_path,
                    folder_id=cloud_media_folder_id,
                    storage=cloud_media_storage,
                    auth_scheme=mv3_auth_scheme,
                )
            except Exception as exc:  # pragma: no cover - exercised by integration
                cloud_media_report = {"ok": False, "error": f"{type(exc).__name__}:{exc}"}
                blockers.append("cloud_media_sidecar_verify_failed")
            if cloud_media_report and not cloud_media_report.get("ok"):
                blockers.extend(str(blocker) for blocker in cloud_media_report.get("blockers", []) if blocker)
            warnings.extend(str(warning) for warning in cloud_media_report.get("warnings", []) if warning)

    qb_matches: List[Dict[str, object]] = []
    qb_error = ""
    qb_scanned_count = 0
    if not qb_base_url:
        blockers.append("qb_base_url_required")
    else:
        try:
            for source_root, source_check in zip(clean_source_roots, source_checks):
                qb_scan = _precise_qb_file_inode_matches(qb_base_url, qb_user, qb_pass, source_check, aliases)
                qb_scanned_count += int(qb_scan.get("scanned_count") or 0)
                inode_matches = qb_scan.get("matches", []) if isinstance(qb_scan.get("matches"), list) else []
                path_scan = _qb_source_path_matches(qb_base_url, qb_user, qb_pass, source_root, aliases)
                qb_scanned_count += int(path_scan.get("scanned_count") or 0)
                path_matches = path_scan.get("matches", []) if isinstance(path_scan.get("matches"), list) else []
                qb_matches.extend(inode_matches + path_matches)
        except Exception as exc:  # pragma: no cover - exercised by integration
            qb_error = f"{type(exc).__name__}:{exc}"
            blockers.append("qb_torrent_check_failed")
    qb_matches = _merge_qb_match_rows(qb_matches)
    if qb_matches:
        blockers.append("qb_linked_torrent_present")

    return {
        "mode": "cloud-source-orphan-multiroot-cleanup-preview",
        "title": title,
        "expected": {
            "tmdbid": expected_tmdbid,
            "episode_count": expected_episode_count,
            "episode_min": expected_episode_min,
            "episode_max": expected_episode_max,
            "source_roots": clean_source_roots,
            "hlink_roots": clean_hlink_roots,
            "required_target_prefix": required_target_prefix,
            "forbidden_target_prefixes": list(forbidden_target_prefixes or []),
            "cloud_media_path": cloud_media_path,
            "cloud_media_folder_id": cloud_media_folder_id,
            "cloud_media_storage": cloud_media_storage,
        },
        "ok": not blockers,
        "ready_for_execute": not blockers,
        "source_roots": source_checks,
        "hlink_roots": hlink_checks,
        "strm": strm_report,
        "cloud_media": cloud_media_report,
        "qbittorrent": {
            "configured": bool(qb_base_url),
            "error": qb_error,
            "scanned_count": qb_scanned_count,
            "linked_count": len(qb_matches),
            "hashes": sorted({str(row.get("hash") or "") for row in qb_matches if row.get("hash")}),
            "matches": qb_matches,
        },
        "blockers": sorted(set(blockers)),
        "warnings": sorted(set(warnings)),
        "safety": (
            "readonly multiroot source-only preview; verifies the combined source episode set, requires hlink roots "
            "to be absent, verifies STRM replacement and cloud sidecars, and scans qBittorrent before allowing "
            "explicit orphan source root cleanup"
        ),
    }


def execute_cloud_hlink_cleanup(
    preview: Dict[str, object],
    qb_base_url: str,
    qb_user: str = "",
    qb_pass: str = "",
    path_aliases: Optional[Dict[str, str]] = None,
    mv3_base_url: str = "",
    mv3_token: str = "",
    mv3_auth_scheme: str = "x-api-key",
    timeout: int = 20,
) -> Dict[str, object]:
    blockers: List[str] = []
    if preview.get("mode") != "cloud-hlink-cleanup-preview":
        blockers.append("preview_mode_not_supported")
    if not preview.get("ready_for_execute"):
        blockers.append("preview_not_ready_for_execute")
    if preview.get("blockers"):
        blockers.append("preview_has_blockers")
    if not qb_base_url:
        blockers.append("qb_base_url_required")

    qb = preview.get("qbittorrent") if isinstance(preview.get("qbittorrent"), dict) else {}
    hashes = [str(item) for item in qb.get("hashes", []) if str(item)] if isinstance(qb.get("hashes"), list) else []
    if not hashes:
        blockers.append("qb_hash_required")
    hlink = preview.get("hlink") if isinstance(preview.get("hlink"), dict) else {}
    hlink_root = str(hlink.get("path") or "")
    if not hlink_root:
        blockers.append("hlink_root_required")

    expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
    strm_report = preview.get("strm") if isinstance(preview.get("strm"), dict) else {}
    strm_roots = [root.get("path") for root in strm_report.get("strm", {}).get("roots", [])] if isinstance(strm_report.get("strm"), dict) else []
    strm_root = str(strm_roots[0] or "") if strm_roots else ""
    if not strm_root:
        blockers.append("strm_root_required")

    cloud_media_path = str(expected.get("cloud_media_path") or "")
    cloud_media_folder_id = str(expected.get("cloud_media_folder_id") or "")
    cloud_media_storage = str(expected.get("cloud_media_storage") or "115-default")
    current_cloud_media: Dict[str, object] = {"skipped": True}
    current_precheck: Dict[str, object] = {}
    if not blockers:
        current_precheck = preview_cloud_hlink_cleanup(
            str(preview.get("title") or ""),
            hlink_root,
            strm_root,
            expected_tmdbid=int(expected.get("tmdbid") or 0),
            expected_episode_count=int(expected.get("episode_count") or 0),
            expected_episode_min=int(expected.get("episode_min") or 0),
            expected_episode_max=int(expected.get("episode_max") or 0),
            qb_base_url=qb_base_url,
            qb_user=qb_user,
            qb_pass=qb_pass,
            path_aliases=path_aliases,
            min_seed_days=int(expected["min_seed_days"]) if expected.get("min_seed_days") is not None else 7,
            required_target_prefix=str(expected.get("required_target_prefix") or ""),
            forbidden_target_prefixes=expected.get("forbidden_target_prefixes") if isinstance(expected.get("forbidden_target_prefixes"), list) else [],
            mv3_base_url=mv3_base_url,
            mv3_token=mv3_token,
            mv3_auth_scheme=mv3_auth_scheme,
            cloud_media_path=cloud_media_path,
            cloud_media_folder_id=cloud_media_folder_id,
            cloud_media_storage=cloud_media_storage,
        )
        current_cloud_media = current_precheck.get("cloud_media") if isinstance(current_precheck.get("cloud_media"), dict) else {"skipped": True}
        if not current_precheck.get("ready_for_execute"):
            blockers.append("current_precheck_not_ready_for_execute")
        current_qb = current_precheck.get("qbittorrent") if isinstance(current_precheck.get("qbittorrent"), dict) else {}
        current_hashes = sorted({str(item) for item in current_qb.get("hashes", []) if str(item)}) if isinstance(current_qb.get("hashes"), list) else []
        if sorted(hashes) != current_hashes:
            blockers.append("current_qb_hashes_mismatch")

    delete_result: Dict[str, object] = {}
    removed_hlink: Dict[str, object] = {}
    aliases = _normalize_aliases(path_aliases or {})
    if not blockers:
        try:
            client = QBClient(qb_base_url, qb_user, qb_pass, timeout=timeout)
            client.login()
            delete_result = client.delete_torrents(hashes, delete_files=True)
            if not delete_result.get("ok"):
                blockers.append("qb_delete_failed")
        except Exception as exc:  # pragma: no cover - exercised by integration
            delete_result = {"ok": False, "error": f"{type(exc).__name__}:{exc}"}
            blockers.append("qb_delete_failed")

    if not blockers:
        removed_hlink = _remove_hlink_root(hlink_root)
        if not removed_hlink.get("ok"):
            blockers.append("hlink_delete_failed")

    verification = _verify_after_execute(preview, qb_base_url, qb_user, qb_pass, aliases) if not blockers else {}
    if verification and not verification.get("ok"):
        blockers.extend(str(blocker) for blocker in verification.get("blockers", []) if blocker)

    return {
        "mode": "cloud-hlink-cleanup-execute",
        "title": preview.get("title", ""),
        "ok": not blockers,
        "approved": True,
        "current_precheck": current_precheck,
        "current_cloud_media": current_cloud_media,
        "qb_delete": delete_result,
        "hlink_delete": removed_hlink,
        "verification": verification,
        "blockers": sorted(set(blockers)),
        "warnings": preview.get("warnings", []) if isinstance(preview.get("warnings"), list) else [],
        "safety": "approved cleanup; qBittorrent delete is called for validated hashes with deleteFiles=true, then only the explicit hlink root is removed",
    }


def execute_cloud_hlink_orphan_cleanup(
    preview: Dict[str, object],
    qb_base_url: str,
    qb_user: str = "",
    qb_pass: str = "",
    path_aliases: Optional[Dict[str, str]] = None,
    mv3_base_url: str = "",
    mv3_token: str = "",
    mv3_auth_scheme: str = "x-api-key",
) -> Dict[str, object]:
    blockers: List[str] = []
    if preview.get("mode") != "cloud-hlink-orphan-cleanup-preview":
        blockers.append("preview_mode_not_supported")
    if not preview.get("ready_for_execute"):
        blockers.append("preview_not_ready_for_execute")
    if preview.get("blockers"):
        blockers.append("preview_has_blockers")
    if not qb_base_url:
        blockers.append("qb_base_url_required")

    hlink = preview.get("hlink") if isinstance(preview.get("hlink"), dict) else {}
    expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
    strm_report = preview.get("strm") if isinstance(preview.get("strm"), dict) else {}
    strm_roots = [root.get("path") for root in strm_report.get("strm", {}).get("roots", [])] if isinstance(strm_report.get("strm"), dict) else []
    hlink_root = str(hlink.get("path") or "")
    strm_root = str(strm_roots[0] or "") if strm_roots else ""
    if not hlink_root:
        blockers.append("hlink_root_required")
    if not strm_root:
        blockers.append("strm_root_required")

    current_precheck: Dict[str, object] = {}
    removed_hlink: Dict[str, object] = {}
    verification: Dict[str, object] = {}
    if not blockers:
        current_precheck = preview_cloud_hlink_orphan_cleanup(
            str(preview.get("title") or ""),
            hlink_root,
            strm_root,
            expected_tmdbid=int(expected.get("tmdbid") or 0),
            expected_episode_count=int(expected.get("episode_count") or 0),
            expected_episode_min=int(expected.get("episode_min") or 0),
            expected_episode_max=int(expected.get("episode_max") or 0),
            qb_base_url=qb_base_url,
            qb_user=qb_user,
            qb_pass=qb_pass,
            path_aliases=path_aliases,
            required_target_prefix=str(expected.get("required_target_prefix") or ""),
            forbidden_target_prefixes=expected.get("forbidden_target_prefixes") if isinstance(expected.get("forbidden_target_prefixes"), list) else [],
            mv3_base_url=mv3_base_url,
            mv3_token=mv3_token,
            mv3_auth_scheme=mv3_auth_scheme,
            cloud_media_path=str(expected.get("cloud_media_path") or ""),
            cloud_media_folder_id=str(expected.get("cloud_media_folder_id") or ""),
            cloud_media_storage=str(expected.get("cloud_media_storage") or "115-default"),
        )
        if not current_precheck.get("ready_for_execute"):
            blockers.append("current_precheck_not_ready_for_execute")

    if not blockers:
        removed_hlink = _remove_hlink_root(hlink_root)
        if not removed_hlink.get("ok"):
            blockers.append("hlink_delete_failed")

    if not blockers:
        verification = _verify_after_orphan_execute(preview)
        if not verification.get("ok"):
            blockers.extend(str(blocker) for blocker in verification.get("blockers", []) if blocker)

    return {
        "mode": "cloud-hlink-orphan-cleanup-execute",
        "title": preview.get("title", ""),
        "ok": not blockers,
        "approved": True,
        "current_precheck": current_precheck,
        "hlink_delete": removed_hlink,
        "verification": verification,
        "blockers": sorted(set(blockers)),
        "warnings": preview.get("warnings", []) if isinstance(preview.get("warnings"), list) else [],
        "safety": "approved hlink-only cleanup; qBittorrent file lists are scanned by inode immediately before deleting only the explicit hlink root",
    }


def execute_cloud_hlink_orphan_multiseason_cleanup(
    preview: Dict[str, object],
    qb_base_url: str,
    qb_user: str = "",
    qb_pass: str = "",
    path_aliases: Optional[Dict[str, str]] = None,
    mv3_base_url: str = "",
    mv3_token: str = "",
    mv3_auth_scheme: str = "x-api-key",
) -> Dict[str, object]:
    blockers: List[str] = []
    if preview.get("mode") != "cloud-hlink-orphan-multiseason-cleanup-preview":
        blockers.append("preview_mode_not_supported")
    if not preview.get("ready_for_execute"):
        blockers.append("preview_not_ready_for_execute")
    if preview.get("blockers"):
        blockers.append("preview_has_blockers")
    if not qb_base_url:
        blockers.append("qb_base_url_required")

    hlink = preview.get("hlink") if isinstance(preview.get("hlink"), dict) else {}
    expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
    hlink_root = str(hlink.get("path") or "")
    season_specs = expected.get("seasons") if isinstance(expected.get("seasons"), list) else []
    if not hlink_root:
        blockers.append("hlink_root_required")
    if not season_specs:
        blockers.append("season_spec_required")

    current_precheck: Dict[str, object] = {}
    removed_hlink: Dict[str, object] = {}
    verification: Dict[str, object] = {}
    if not blockers:
        current_precheck = preview_cloud_hlink_orphan_multiseason_cleanup(
            str(preview.get("title") or ""),
            hlink_root,
            season_specs,
            expected_tmdbid=int(expected.get("tmdbid") or 0),
            qb_base_url=qb_base_url,
            qb_user=qb_user,
            qb_pass=qb_pass,
            path_aliases=path_aliases,
            required_target_prefix=str(expected.get("required_target_prefix") or ""),
            forbidden_target_prefixes=expected.get("forbidden_target_prefixes") if isinstance(expected.get("forbidden_target_prefixes"), list) else [],
            mv3_base_url=mv3_base_url,
            mv3_token=mv3_token,
            mv3_auth_scheme=mv3_auth_scheme,
            cloud_media_path=str(expected.get("cloud_media_path") or ""),
            cloud_media_folder_id=str(expected.get("cloud_media_folder_id") or ""),
            cloud_media_storage=str(expected.get("cloud_media_storage") or "115-default"),
        )
        if not current_precheck.get("ready_for_execute"):
            blockers.append("current_precheck_not_ready_for_execute")

    if not blockers:
        removed_hlink = _remove_hlink_root(hlink_root)
        if not removed_hlink.get("ok"):
            blockers.append("hlink_delete_failed")

    if not blockers:
        verification = _verify_after_multiseason_orphan_execute(preview)
        if not verification.get("ok"):
            blockers.extend(str(blocker) for blocker in verification.get("blockers", []) if blocker)

    return {
        "mode": "cloud-hlink-orphan-multiseason-cleanup-execute",
        "title": preview.get("title", ""),
        "ok": not blockers,
        "approved": True,
        "current_precheck": current_precheck,
        "hlink_delete": removed_hlink,
        "verification": verification,
        "blockers": sorted(set(blockers)),
        "warnings": preview.get("warnings", []) if isinstance(preview.get("warnings"), list) else [],
        "safety": "approved multiseason hlink-only cleanup; qBittorrent file lists are scanned by inode immediately before deleting only the explicit hlink root; cloud media is never scraped or deleted",
    }


def execute_cloud_hlink_source_multiseason_cleanup(
    preview: Dict[str, object],
    qb_base_url: str,
    qb_user: str = "",
    qb_pass: str = "",
    path_aliases: Optional[Dict[str, str]] = None,
    mv3_base_url: str = "",
    mv3_token: str = "",
    mv3_auth_scheme: str = "x-api-key",
    timeout: int = 20,
) -> Dict[str, object]:
    blockers: List[str] = []
    if preview.get("mode") != "cloud-hlink-source-multiseason-cleanup-preview":
        blockers.append("preview_mode_not_supported")
    if not preview.get("ready_for_execute"):
        blockers.append("preview_not_ready_for_execute")
    if preview.get("blockers"):
        blockers.append("preview_has_blockers")
    if not qb_base_url:
        blockers.append("qb_base_url_required")

    expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
    hashes = _normalize_full_hashes(expected.get("qb_hashes") if isinstance(expected.get("qb_hashes"), list) else [])
    source_root = str(expected.get("source_root") or "")
    hlink_root = str(expected.get("hlink_root") or "")
    season_specs = expected.get("seasons") if isinstance(expected.get("seasons"), list) else []
    if not hashes:
        blockers.append("expected_qb_hash_required")
    if any(not FULL_HASH_PATTERN.match(hash_value) for hash_value in hashes):
        blockers.append("expected_qb_hash_must_be_full")
    if not source_root:
        blockers.append("source_root_required")
    if not hlink_root:
        blockers.append("hlink_root_required")
    if not season_specs:
        blockers.append("season_spec_required")

    current_precheck: Dict[str, object] = {}
    delete_result: Dict[str, object] = {}
    removed_hlink: Dict[str, object] = {}
    verification: Dict[str, object] = {}
    aliases = _normalize_aliases(path_aliases or {})
    if not blockers:
        current_precheck = preview_cloud_hlink_source_multiseason_cleanup(
            str(preview.get("title") or ""),
            source_root,
            hlink_root,
            season_specs,
            hashes,
            expected_tmdbid=int(expected.get("tmdbid") or 0),
            qb_base_url=qb_base_url,
            qb_user=qb_user,
            qb_pass=qb_pass,
            path_aliases=path_aliases,
            min_seed_days=int(expected.get("min_seed_days") or 0),
            required_target_prefix=str(expected.get("required_target_prefix") or ""),
            forbidden_target_prefixes=expected.get("forbidden_target_prefixes") if isinstance(expected.get("forbidden_target_prefixes"), list) else [],
            mv3_base_url=mv3_base_url,
            mv3_token=mv3_token,
            mv3_auth_scheme=mv3_auth_scheme,
            cloud_media_path=str(expected.get("cloud_media_path") or ""),
            cloud_media_folder_id=str(expected.get("cloud_media_folder_id") or ""),
            cloud_media_storage=str(expected.get("cloud_media_storage") or "115-default"),
            timeout=timeout,
        )
        if not current_precheck.get("ready_for_execute"):
            blockers.append("current_precheck_not_ready_for_execute")

    if not blockers:
        try:
            client = QBClient(qb_base_url, qb_user, qb_pass, timeout=timeout)
            client.login()
            delete_result = client.delete_torrents(hashes, delete_files=True)
            if not delete_result.get("ok"):
                blockers.append("qb_delete_failed")
        except Exception as exc:  # pragma: no cover - exercised by integration
            delete_result = {"ok": False, "error": f"{type(exc).__name__}:{exc}"}
            blockers.append("qb_delete_failed")

    if not blockers:
        removed_hlink = _remove_hlink_root(hlink_root)
        if not removed_hlink.get("ok"):
            blockers.append("hlink_delete_failed")

    if not blockers:
        verification = _verify_after_hlink_source_multiseason_execute(preview, qb_base_url, qb_user, qb_pass, aliases, timeout=timeout)
        if not verification.get("ok"):
            blockers.extend(str(blocker) for blocker in verification.get("blockers", []) if blocker)

    return {
        "mode": "cloud-hlink-source-multiseason-cleanup-execute",
        "title": preview.get("title", ""),
        "ok": not blockers,
        "approved": True,
        "delete_files": True,
        "current_precheck": current_precheck,
        "qb_delete": delete_result,
        "hlink_delete": removed_hlink,
        "verification": verification,
        "blockers": sorted(set(blockers)),
        "warnings": preview.get("warnings", []) if isinstance(preview.get("warnings"), list) else [],
        "safety": (
            "approved multiseason qB+hlink/source cleanup; after a fresh preview passes, qB deleteFiles=true is "
            "called only for explicit full hashes, only the explicit hlink root is removed, and post-verify checks "
            "qB absence, source absence/no-video, and STRM completeness"
        ),
    }


def execute_cloud_source_residual_cleanup(
    preview: Dict[str, object],
    qb_base_url: str,
    qb_user: str = "",
    qb_pass: str = "",
    path_aliases: Optional[Dict[str, str]] = None,
    mv3_base_url: str = "",
    mv3_token: str = "",
    mv3_auth_scheme: str = "x-api-key",
    timeout: int = 20,
) -> Dict[str, object]:
    blockers: List[str] = []
    if preview.get("mode") != "cloud-source-residual-cleanup-preview":
        blockers.append("preview_mode_not_supported")
    if not preview.get("ready_for_execute"):
        blockers.append("preview_not_ready_for_execute")
    if preview.get("blockers"):
        blockers.append("preview_has_blockers")
    if not qb_base_url:
        blockers.append("qb_base_url_required")

    expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
    hashes = _normalize_full_hashes(expected.get("absent_qb_hashes") if isinstance(expected.get("absent_qb_hashes"), list) else [])
    source_root = str(expected.get("source_root") or "")
    season_specs = expected.get("seasons") if isinstance(expected.get("seasons"), list) else []
    if not hashes:
        blockers.append("expected_absent_qb_hash_required")
    if any(not FULL_HASH_PATTERN.match(hash_value) for hash_value in hashes):
        blockers.append("expected_absent_qb_hash_must_be_full")
    if not source_root:
        blockers.append("source_root_required")
    if not season_specs:
        blockers.append("season_spec_required")

    current_precheck: Dict[str, object] = {}
    removed_sources: Dict[str, object] = {}
    verification: Dict[str, object] = {}
    if not blockers:
        current_precheck = preview_cloud_source_residual_cleanup(
            str(preview.get("title") or ""),
            source_root,
            season_specs,
            hashes,
            expected_tmdbid=int(expected.get("tmdbid") or 0),
            qb_base_url=qb_base_url,
            qb_user=qb_user,
            qb_pass=qb_pass,
            path_aliases=path_aliases,
            required_target_prefix=str(expected.get("required_target_prefix") or ""),
            forbidden_target_prefixes=expected.get("forbidden_target_prefixes") if isinstance(expected.get("forbidden_target_prefixes"), list) else [],
            mv3_base_url=mv3_base_url,
            mv3_token=mv3_token,
            mv3_auth_scheme=mv3_auth_scheme,
            cloud_media_path=str(expected.get("cloud_media_path") or ""),
            cloud_media_folder_id=str(expected.get("cloud_media_folder_id") or ""),
            cloud_media_storage=str(expected.get("cloud_media_storage") or "115-default"),
            timeout=timeout,
        )
        if not current_precheck.get("ready_for_execute"):
            blockers.append("current_precheck_not_ready_for_execute")

    if not blockers:
        explicit_source = current_precheck.get("explicit_source") if isinstance(current_precheck.get("explicit_source"), dict) else {}
        source_paths = [
            str(row.get("path") or "")
            for row in (explicit_source.get("paths") if isinstance(explicit_source.get("paths"), list) else [])
            if isinstance(row, dict) and row.get("video")
        ]
        removed_sources = _remove_explicit_source_files(source_paths, source_root)
        if not removed_sources.get("ok"):
            blockers.append("source_residual_delete_failed")

    if not blockers:
        verification = _verify_after_source_residual_execute(preview, qb_base_url, qb_user, qb_pass, timeout=timeout)
        if not verification.get("ok"):
            blockers.extend(str(blocker) for blocker in verification.get("blockers", []) if blocker)

    return {
        "mode": "cloud-source-residual-cleanup-execute",
        "title": preview.get("title", ""),
        "ok": not blockers,
        "approved": True,
        "current_precheck": current_precheck,
        "source_delete": removed_sources,
        "verification": verification,
        "blockers": sorted(set(blockers)),
        "warnings": preview.get("warnings", []) if isinstance(preview.get("warnings"), list) else [],
        "safety": (
            "approved residual source cleanup; after a fresh preview passes, only explicit source video paths inside "
            "the narrow source root are unlinked, then qB absence, source no-video state, and STRM completeness are verified"
        ),
    }


def execute_cloud_source_orphan_cleanup(
    preview: Dict[str, object],
    qb_base_url: str,
    qb_user: str = "",
    qb_pass: str = "",
    path_aliases: Optional[Dict[str, str]] = None,
    mv3_base_url: str = "",
    mv3_token: str = "",
    mv3_auth_scheme: str = "x-api-key",
) -> Dict[str, object]:
    blockers: List[str] = []
    if preview.get("mode") != "cloud-source-orphan-cleanup-preview":
        blockers.append("preview_mode_not_supported")
    if not preview.get("ready_for_execute"):
        blockers.append("preview_not_ready_for_execute")
    if preview.get("blockers"):
        blockers.append("preview_has_blockers")
    if not qb_base_url:
        blockers.append("qb_base_url_required")

    source = preview.get("source") if isinstance(preview.get("source"), dict) else {}
    expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
    strm_report = preview.get("strm") if isinstance(preview.get("strm"), dict) else {}
    strm_roots = [root.get("path") for root in strm_report.get("strm", {}).get("roots", [])] if isinstance(strm_report.get("strm"), dict) else []
    source_root = str(source.get("path") or "")
    strm_root = str(strm_roots[0] or "") if strm_roots else ""
    if not source_root:
        blockers.append("source_root_required")
    if not strm_root:
        blockers.append("strm_root_required")

    current_precheck: Dict[str, object] = {}
    removed_source: Dict[str, object] = {}
    verification: Dict[str, object] = {}
    if not blockers:
        current_precheck = preview_cloud_source_orphan_cleanup(
            str(preview.get("title") or ""),
            source_root,
            strm_root,
            expected_tmdbid=int(expected.get("tmdbid") or 0),
            expected_episode_count=int(expected.get("episode_count") or 0),
            expected_episode_min=int(expected.get("episode_min") or 0),
            expected_episode_max=int(expected.get("episode_max") or 0),
            qb_base_url=qb_base_url,
            qb_user=qb_user,
            qb_pass=qb_pass,
            path_aliases=path_aliases,
            required_target_prefix=str(expected.get("required_target_prefix") or ""),
            forbidden_target_prefixes=expected.get("forbidden_target_prefixes") if isinstance(expected.get("forbidden_target_prefixes"), list) else [],
            mv3_base_url=mv3_base_url,
            mv3_token=mv3_token,
            mv3_auth_scheme=mv3_auth_scheme,
            cloud_media_path=str(expected.get("cloud_media_path") or ""),
            cloud_media_folder_id=str(expected.get("cloud_media_folder_id") or ""),
            cloud_media_storage=str(expected.get("cloud_media_storage") or "115-default"),
        )
        if not current_precheck.get("ready_for_execute"):
            blockers.append("current_precheck_not_ready_for_execute")

    if not blockers:
        removed_source = _remove_source_root(source_root)
        if not removed_source.get("ok"):
            blockers.append("source_delete_failed")

    if not blockers:
        verification = _verify_after_source_orphan_execute(preview)
        if not verification.get("ok"):
            blockers.extend(str(blocker) for blocker in verification.get("blockers", []) if blocker)

    return {
        "mode": "cloud-source-orphan-cleanup-execute",
        "title": preview.get("title", ""),
        "ok": not blockers,
        "approved": True,
        "current_precheck": current_precheck,
        "source_delete": removed_source,
        "verification": verification,
        "blockers": sorted(set(blockers)),
        "warnings": preview.get("warnings", []) if isinstance(preview.get("warnings"), list) else [],
        "safety": "approved source-only cleanup; qBittorrent is rechecked immediately before deleting only the explicit orphan source root; STRM, cloud media, hlink, and Emby are not modified",
    }


def execute_cloud_source_orphan_multiroot_cleanup(
    preview: Dict[str, object],
    qb_base_url: str,
    qb_user: str = "",
    qb_pass: str = "",
    path_aliases: Optional[Dict[str, str]] = None,
    mv3_base_url: str = "",
    mv3_token: str = "",
    mv3_auth_scheme: str = "x-api-key",
) -> Dict[str, object]:
    blockers: List[str] = []
    if preview.get("mode") != "cloud-source-orphan-multiroot-cleanup-preview":
        blockers.append("preview_mode_not_supported")
    if not preview.get("ready_for_execute"):
        blockers.append("preview_not_ready_for_execute")
    if preview.get("blockers"):
        blockers.append("preview_has_blockers")
    if not qb_base_url:
        blockers.append("qb_base_url_required")

    expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
    source_roots = _unique_paths(expected.get("source_roots") if isinstance(expected.get("source_roots"), list) else [])
    hlink_roots = _unique_paths(expected.get("hlink_roots") if isinstance(expected.get("hlink_roots"), list) else [])
    strm_report = preview.get("strm") if isinstance(preview.get("strm"), dict) else {}
    strm_roots = [root.get("path") for root in strm_report.get("strm", {}).get("roots", [])] if isinstance(strm_report.get("strm"), dict) else []
    strm_root = str(strm_roots[0] or "") if strm_roots else ""
    if not source_roots:
        blockers.append("source_root_required")
    if not strm_root:
        blockers.append("strm_root_required")

    current_precheck: Dict[str, object] = {}
    removed_sources: List[Dict[str, object]] = []
    verification: Dict[str, object] = {}
    if not blockers:
        current_precheck = preview_cloud_source_orphan_multiroot_cleanup(
            str(preview.get("title") or ""),
            source_roots,
            strm_root,
            expected_tmdbid=int(expected.get("tmdbid") or 0),
            expected_episode_count=int(expected.get("episode_count") or 0),
            expected_episode_min=int(expected.get("episode_min") or 0),
            expected_episode_max=int(expected.get("episode_max") or 0),
            hlink_roots=hlink_roots,
            qb_base_url=qb_base_url,
            qb_user=qb_user,
            qb_pass=qb_pass,
            path_aliases=path_aliases,
            required_target_prefix=str(expected.get("required_target_prefix") or ""),
            forbidden_target_prefixes=expected.get("forbidden_target_prefixes") if isinstance(expected.get("forbidden_target_prefixes"), list) else [],
            mv3_base_url=mv3_base_url,
            mv3_token=mv3_token,
            mv3_auth_scheme=mv3_auth_scheme,
            cloud_media_path=str(expected.get("cloud_media_path") or ""),
            cloud_media_folder_id=str(expected.get("cloud_media_folder_id") or ""),
            cloud_media_storage=str(expected.get("cloud_media_storage") or "115-default"),
        )
        if not current_precheck.get("ready_for_execute"):
            blockers.append("current_precheck_not_ready_for_execute")

    if not blockers:
        for source_root in source_roots:
            removed = _remove_source_root(source_root)
            removed_sources.append(removed)
            if not removed.get("ok"):
                blockers.append("source_delete_failed")

    if not blockers:
        verification = _verify_after_source_multiroot_orphan_execute(preview)
        if not verification.get("ok"):
            blockers.extend(str(blocker) for blocker in verification.get("blockers", []) if blocker)

    return {
        "mode": "cloud-source-orphan-multiroot-cleanup-execute",
        "title": preview.get("title", ""),
        "ok": not blockers,
        "approved": True,
        "current_precheck": current_precheck,
        "source_delete": removed_sources,
        "verification": verification,
        "blockers": sorted(set(blockers)),
        "warnings": preview.get("warnings", []) if isinstance(preview.get("warnings"), list) else [],
        "safety": (
            "approved multiroot source-only cleanup; qBittorrent and hlink absence are rechecked immediately before "
            "deleting only the explicit orphan source roots; STRM, cloud media, hlink, and Emby are not modified"
        ),
    }


def cleanup_empty_hlink_root(title: str, hlink_root: str, expected_tmdbid: int = 0, approve_delete: bool = False) -> Dict[str, object]:
    blockers: List[str] = []
    hlink_check = _hlink_root_check(hlink_root)
    if not hlink_check.get("exists"):
        blockers.append("hlink_root_missing")
    if int(hlink_check.get("video_count") or 0) > 0:
        blockers.append("hlink_root_contains_video_files")
    if not approve_delete:
        blockers.append("approval_required")

    delete_result: Dict[str, object] = {}
    if not blockers:
        delete_result = _remove_hlink_root(hlink_root)
        if not delete_result.get("ok"):
            blockers.append("hlink_delete_failed")

    return {
        "mode": "hlink-empty-root-cleanup",
        "title": title,
        "expected": {"tmdbid": expected_tmdbid},
        "ok": not blockers,
        "approved": approve_delete,
        "hlink": hlink_check,
        "delete": delete_result,
        "blockers": sorted(set(blockers)),
        "warnings": [],
        "safety": "approved cleanup only for one explicit hlink root that contains no video files; qBittorrent, STRM, cloud files, and Emby are not modified",
    }


def _verify_after_source_orphan_execute(preview: Dict[str, object]) -> Dict[str, object]:
    blockers: List[str] = []
    source = preview.get("source") if isinstance(preview.get("source"), dict) else {}
    expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
    strm_report = preview.get("strm") if isinstance(preview.get("strm"), dict) else {}
    strm_roots = [root.get("path") for root in strm_report.get("strm", {}).get("roots", [])] if isinstance(strm_report.get("strm"), dict) else []
    strm_verify = verify_strm_paths(
        str(preview.get("title") or ""),
        [str(path) for path in strm_roots if path],
        expected_episode_count=int(expected.get("episode_count") or 0),
        expected_episode_min=int(expected.get("episode_min") or 0),
        expected_episode_max=int(expected.get("episode_max") or 0),
        required_target_prefix=str(expected.get("required_target_prefix") or ""),
        forbidden_target_prefixes=expected.get("forbidden_target_prefixes") if isinstance(expected.get("forbidden_target_prefixes"), list) else [],
    )
    if not strm_verify.get("ok"):
        blockers.extend(str(blocker) for blocker in strm_verify.get("blockers", []) if blocker)
    source_exists = Path(str(source.get("path") or "")).exists()
    if source_exists:
        blockers.append("source_root_still_exists")
    return {
        "ok": not blockers,
        "strm": strm_verify,
        "source_exists": source_exists,
        "blockers": sorted(set(blockers)),
    }


def _verify_after_source_multiroot_orphan_execute(preview: Dict[str, object]) -> Dict[str, object]:
    blockers: List[str] = []
    expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
    source_roots = _unique_paths(expected.get("source_roots") if isinstance(expected.get("source_roots"), list) else [])
    hlink_roots = _unique_paths(expected.get("hlink_roots") if isinstance(expected.get("hlink_roots"), list) else [])
    strm_report = preview.get("strm") if isinstance(preview.get("strm"), dict) else {}
    strm_roots = [root.get("path") for root in strm_report.get("strm", {}).get("roots", [])] if isinstance(strm_report.get("strm"), dict) else []
    strm_verify = verify_strm_paths(
        str(preview.get("title") or ""),
        [str(path) for path in strm_roots if path],
        expected_episode_count=int(expected.get("episode_count") or 0),
        expected_episode_min=int(expected.get("episode_min") or 0),
        expected_episode_max=int(expected.get("episode_max") or 0),
        required_target_prefix=str(expected.get("required_target_prefix") or ""),
        forbidden_target_prefixes=expected.get("forbidden_target_prefixes") if isinstance(expected.get("forbidden_target_prefixes"), list) else [],
    )
    if not strm_verify.get("ok"):
        blockers.extend(str(blocker) for blocker in strm_verify.get("blockers", []) if blocker)

    source_checks = [_source_root_check(path) for path in source_roots]
    if any(check.get("exists") for check in source_checks):
        blockers.append("source_root_still_exists")
    hlink_checks = [_hlink_root_check(path) for path in hlink_roots]
    if any(check.get("exists") for check in hlink_checks):
        blockers.append("hlink_root_still_exists")

    return {
        "ok": not blockers,
        "strm": strm_verify,
        "source_roots": source_checks,
        "hlink_roots": hlink_checks,
        "blockers": sorted(set(blockers)),
    }


def _verify_after_hlink_source_multiseason_execute(
    preview: Dict[str, object],
    qb_base_url: str,
    qb_user: str,
    qb_pass: str,
    aliases: Dict[str, str],
    timeout: int = 20,
) -> Dict[str, object]:
    blockers: List[str] = []
    expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
    hashes = _normalize_full_hashes(expected.get("qb_hashes") if isinstance(expected.get("qb_hashes"), list) else [])
    source_root = str(expected.get("source_root") or "")
    hlink_root = str(expected.get("hlink_root") or "")
    season_specs = expected.get("seasons") if isinstance(expected.get("seasons"), list) else []

    strm_verifications: List[Dict[str, object]] = []
    for spec in season_specs:
        if not isinstance(spec, dict):
            continue
        target_prefix = str(spec.get("required_target_prefix") or expected.get("required_target_prefix") or "")
        strm_verify = verify_strm_paths(
            str(preview.get("title") or ""),
            [str(spec.get("strm_root") or "")],
            expected_episode_count=int(spec.get("expected_episode_count") or 0),
            expected_episode_min=int(spec.get("expected_episode_min") or 0),
            expected_episode_max=int(spec.get("expected_episode_max") or 0),
            required_target_prefix=target_prefix,
            forbidden_target_prefixes=expected.get("forbidden_target_prefixes") if isinstance(expected.get("forbidden_target_prefixes"), list) else [],
        )
        if not strm_verify.get("ok"):
            blockers.extend(str(blocker) for blocker in strm_verify.get("blockers", []) if blocker)
        strm_verifications.append({"season": int(spec.get("season") or 0), "report": strm_verify})

    remaining: List[Dict[str, object]] = []
    try:
        client = QBClient(qb_base_url, qb_user, qb_pass, timeout=timeout)
        client.login()
        for item in client.torrents():
            if str(item.get("hash") or "").lower() in hashes:
                remaining.append(_precise_qb_match_row(item, []))
    except Exception as exc:  # pragma: no cover - exercised by integration
        blockers.append("qb_verify_failed")
        remaining.append({"error": f"{type(exc).__name__}:{exc}"})
    if remaining:
        blockers.append("qb_torrent_still_present")

    source_check = _source_root_check(source_root)
    if source_check.get("exists") and int(source_check.get("video_count") or 0) > 0:
        blockers.append("source_root_still_contains_video_files")
    hlink_check = _hlink_root_check(hlink_root)
    if hlink_check.get("exists"):
        blockers.append("hlink_root_still_exists")

    return {
        "ok": not blockers,
        "strm_seasons": strm_verifications,
        "qb_remaining": remaining,
        "source": source_check,
        "hlink": hlink_check,
        "blockers": sorted(set(blockers)),
    }


def _verify_after_source_residual_execute(
    preview: Dict[str, object],
    qb_base_url: str,
    qb_user: str,
    qb_pass: str,
    timeout: int = 20,
) -> Dict[str, object]:
    blockers: List[str] = []
    expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
    hashes = _normalize_full_hashes(expected.get("absent_qb_hashes") if isinstance(expected.get("absent_qb_hashes"), list) else [])
    source_root = str(expected.get("source_root") or "")
    season_specs = expected.get("seasons") if isinstance(expected.get("seasons"), list) else []

    strm_verifications: List[Dict[str, object]] = []
    for spec in season_specs:
        if not isinstance(spec, dict):
            continue
        target_prefix = str(spec.get("required_target_prefix") or expected.get("required_target_prefix") or "")
        strm_verify = verify_strm_paths(
            str(preview.get("title") or ""),
            [str(spec.get("strm_root") or "")],
            expected_episode_count=int(spec.get("expected_episode_count") or 0),
            expected_episode_min=int(spec.get("expected_episode_min") or 0),
            expected_episode_max=int(spec.get("expected_episode_max") or 0),
            required_target_prefix=target_prefix,
            forbidden_target_prefixes=expected.get("forbidden_target_prefixes") if isinstance(expected.get("forbidden_target_prefixes"), list) else [],
        )
        if not strm_verify.get("ok"):
            blockers.extend(str(blocker) for blocker in strm_verify.get("blockers", []) if blocker)
        strm_verifications.append({"season": int(spec.get("season") or 0), "report": strm_verify})

    qb_absence = _qb_expected_hash_absence_check(qb_base_url, qb_user, qb_pass, hashes, timeout=timeout)
    blockers.extend(str(blocker) for blocker in qb_absence.get("blockers", []) if blocker)

    source_check = _source_root_check(source_root)
    if source_check.get("exists") and int(source_check.get("video_count") or 0) > 0:
        blockers.append("source_root_still_contains_video_files")

    return {
        "ok": not blockers,
        "strm_seasons": strm_verifications,
        "qbittorrent": qb_absence,
        "source": source_check,
        "blockers": sorted(set(blockers)),
    }


def _verify_after_orphan_execute(preview: Dict[str, object]) -> Dict[str, object]:
    blockers: List[str] = []
    hlink = preview.get("hlink") if isinstance(preview.get("hlink"), dict) else {}
    expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
    strm_report = preview.get("strm") if isinstance(preview.get("strm"), dict) else {}
    strm_roots = [root.get("path") for root in strm_report.get("strm", {}).get("roots", [])] if isinstance(strm_report.get("strm"), dict) else []
    strm_verify = verify_strm_paths(
        str(preview.get("title") or ""),
        [str(path) for path in strm_roots if path],
        expected_episode_count=int(expected.get("episode_count") or 0),
        expected_episode_min=int(expected.get("episode_min") or 0),
        expected_episode_max=int(expected.get("episode_max") or 0),
        required_target_prefix=str(expected.get("required_target_prefix") or ""),
        forbidden_target_prefixes=expected.get("forbidden_target_prefixes") if isinstance(expected.get("forbidden_target_prefixes"), list) else [],
    )
    if not strm_verify.get("ok"):
        blockers.extend(str(blocker) for blocker in strm_verify.get("blockers", []) if blocker)
    hlink_exists = Path(str(hlink.get("path") or "")).exists()
    if hlink_exists:
        blockers.append("hlink_root_still_exists")
    return {
        "ok": not blockers,
        "strm": strm_verify,
        "hlink_exists": hlink_exists,
        "blockers": sorted(set(blockers)),
    }


def _verify_after_multiseason_orphan_execute(preview: Dict[str, object]) -> Dict[str, object]:
    blockers: List[str] = []
    hlink = preview.get("hlink") if isinstance(preview.get("hlink"), dict) else {}
    expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
    specs = expected.get("seasons") if isinstance(expected.get("seasons"), list) else []
    strm_verifications: List[Dict[str, object]] = []
    for spec in specs:
        if not isinstance(spec, dict):
            continue
        expected_episodes = [int(item) for item in spec.get("expected_episodes", []) if int(item) > 0] if isinstance(spec.get("expected_episodes"), list) else []
        verify_count = 0 if expected_episodes else int(spec.get("expected_episode_count") or 0)
        verify_min = 0 if expected_episodes else int(spec.get("expected_episode_min") or 0)
        verify_max = 0 if expected_episodes else int(spec.get("expected_episode_max") or 0)
        strm_verify = verify_strm_paths(
            str(preview.get("title") or ""),
            [str(spec.get("strm_root") or "")],
            expected_episode_count=verify_count,
            expected_episode_min=verify_min,
            expected_episode_max=verify_max,
            required_target_prefix=str(expected.get("required_target_prefix") or ""),
            forbidden_target_prefixes=expected.get("forbidden_target_prefixes") if isinstance(expected.get("forbidden_target_prefixes"), list) else [],
        )
        combined = strm_verify.get("strm", {}).get("combined", {}) if isinstance(strm_verify.get("strm"), dict) else {}
        episodes = set(int(item) for item in combined.get("episodes", []) if isinstance(item, int) and int(item) > 0) if isinstance(combined.get("episodes"), list) else set()
        missing_expected = [episode for episode in expected_episodes if episode not in episodes]
        if missing_expected:
            blockers.append("strm_expected_episodes_missing")
        if not strm_verify.get("ok"):
            blockers.extend(str(blocker) for blocker in strm_verify.get("blockers", []) if blocker)
        strm_verifications.append({"season": int(spec.get("season") or 0), "missing_expected_episodes": missing_expected, "report": strm_verify})
    hlink_exists = Path(str(hlink.get("path") or "")).exists()
    if hlink_exists:
        blockers.append("hlink_root_still_exists")
    return {
        "ok": not blockers,
        "strm_seasons": strm_verifications,
        "hlink_exists": hlink_exists,
        "blockers": sorted(set(blockers)),
    }


def render_cloud_hlink_cleanup(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    hlink = report.get("hlink") if isinstance(report.get("hlink"), dict) else {}
    source = report.get("source") if isinstance(report.get("source"), dict) else {}
    qb = report.get("qbittorrent") if isinstance(report.get("qbittorrent"), dict) else {}
    cloud_media = report.get("cloud_media") if isinstance(report.get("cloud_media"), dict) else {}
    current_cloud_media = report.get("current_cloud_media") if isinstance(report.get("current_cloud_media"), dict) else {}
    cloud_scan = cloud_media.get("scan") if isinstance(cloud_media.get("scan"), dict) else {}
    if not cloud_scan and isinstance(current_cloud_media.get("scan"), dict):
        cloud_scan = current_cloud_media.get("scan")
    lines = [
        "# Cloud Hlink Cleanup",
        "",
        f"- Title: `{report.get('title', '')}`",
        f"- OK: `{bool(report.get('ok'))}`",
        f"- Ready: `{bool(report.get('ready_for_execute', report.get('ok')))}`",
        f"- hlink root: `{hlink.get('path', '')}`",
        f"- hlink videos: `{hlink.get('video_count', 0)}`",
        f"- source root: `{source.get('path', '')}`",
        f"- source videos: `{source.get('video_count', 0)}`",
        f"- qB matches: `{qb.get('matched_count', 0)}`",
        f"- qB hashes: `{qb.get('hashes', [])}`",
        f"- Cloud metadata sidecars: `{cloud_scan.get('metadata_sidecar_file_count', 0)}`",
        "- Safety: preview is readonly; execute only mutates approved qB hashes and the explicit hlink root.",
    ]
    strm_seasons = report.get("strm_seasons")
    if isinstance(strm_seasons, list) and strm_seasons:
        lines.extend(["", "## STRM Seasons", "", "| Season | Root | Episodes | Missing expected |", "| ---: | --- | ---: | --- |"])
        for item in strm_seasons:
            if not isinstance(item, dict):
                continue
            lines.append(
                "| {season} | {root} | {count} | {missing} |".format(
                    season=item.get("season", ""),
                    root=str(item.get("strm_root") or ""),
                    count=len(item.get("episodes", [])) if isinstance(item.get("episodes"), list) else 0,
                    missing=str(item.get("missing_expected_episodes", [])),
                )
            )
    blockers = report.get("blockers")
    if isinstance(blockers, list) and blockers:
        lines.extend(["", "## Blockers", ""])
        lines.extend(f"- `{blocker}`" for blocker in blockers)
    warnings = report.get("warnings")
    if isinstance(warnings, list) and warnings:
        lines.extend(["", "## Warnings", ""])
        lines.extend(f"- `{warning}`" for warning in warnings)
    return "\n".join(lines)


def _normalize_multiseason_specs(season_specs: Sequence[Dict[str, object]]) -> Tuple[List[Dict[str, object]], List[str]]:
    blockers: List[str] = []
    rows: List[Dict[str, object]] = []
    seen: Set[int] = set()
    for raw in season_specs:
        if not isinstance(raw, dict):
            blockers.append("season_spec_invalid")
            continue
        try:
            season = int(raw.get("season") or 0)
            expected_episode_count = int(raw.get("expected_episode_count") or raw.get("episode_count") or 0)
            expected_episode_min = int(raw.get("expected_episode_min") or raw.get("episode_min") or 0)
            expected_episode_max = int(raw.get("expected_episode_max") or raw.get("episode_max") or 0)
            expected_episodes = sorted({int(item) for item in raw.get("expected_episodes", []) if int(item) > 0}) if isinstance(raw.get("expected_episodes"), list) else []
        except (TypeError, ValueError):
            blockers.append("season_spec_invalid")
            continue
        strm_root = str(raw.get("strm_root") or raw.get("root") or "").strip()
        if season <= 0:
            blockers.append("season_spec_season_required")
        if season in seen:
            blockers.append("season_spec_duplicate_season")
        if not strm_root:
            blockers.append("season_spec_strm_root_required")
        if expected_episodes:
            if not expected_episode_count:
                expected_episode_count = len(expected_episodes)
            if not expected_episode_min:
                expected_episode_min = min(expected_episodes)
            if not expected_episode_max:
                expected_episode_max = max(expected_episodes)
        elif expected_episode_count and expected_episode_min and expected_episode_max:
            possible_count = expected_episode_max - expected_episode_min + 1
            if possible_count < expected_episode_count:
                blockers.append("season_spec_episode_range_invalid")
        rows.append(
            {
                "season": season,
                "strm_root": strm_root,
                "expected_episode_count": expected_episode_count,
                "expected_episode_min": expected_episode_min,
                "expected_episode_max": expected_episode_max,
                "expected_episodes": expected_episodes,
            }
        )
        seen.add(season)
    return rows, sorted(set(blockers))


def _single_season_hlink_episode_coverage(
    hlink_root: str,
    expected_episode_count: int,
    expected_episode_min: int,
    expected_episode_max: int,
) -> Dict[str, object]:
    expected: Set[int] = set()
    if expected_episode_min and expected_episode_max and expected_episode_min <= expected_episode_max:
        expected = set(range(expected_episode_min, expected_episode_max + 1))
    elif expected_episode_count:
        expected = set(range(1, expected_episode_count + 1))

    hlink_episodes = _hlink_episode_map(hlink_root)
    rows = hlink_episodes.get("rows") if isinstance(hlink_episodes.get("rows"), list) else []
    episodes = sorted({int(row.get("episode") or 0) for row in rows if isinstance(row, dict) and int(row.get("episode") or 0) > 0})
    seasons = sorted({int(row.get("season") or 0) for row in rows if isinstance(row, dict) and int(row.get("season") or 0) > 0})
    duplicate_pairs = hlink_episodes.get("duplicate_episode_pairs") if isinstance(hlink_episodes.get("duplicate_episode_pairs"), list) else []

    blockers: List[str] = []
    warnings: List[str] = []
    if expected_episode_count and not rows:
        blockers.append("hlink_episode_signal_missing")
    if hlink_episodes.get("unmatched_count"):
        blockers.append("hlink_episode_signal_missing")
    if len(seasons) > 1:
        blockers.append("hlink_multiple_seasons_detected")

    missing = [episode for episode in sorted(expected) if episode not in episodes]
    unexpected = [episode for episode in episodes if expected and episode not in expected]
    if missing:
        blockers.append("hlink_expected_episodes_missing")
    if unexpected:
        blockers.append("hlink_unexpected_episodes_present")
    if expected_episode_count and not expected and len(episodes) != expected_episode_count:
        blockers.append("hlink_episode_count_mismatch")
    if duplicate_pairs:
        warnings.append("hlink_duplicate_episode_files")

    return {
        "complete": bool(expected) and not blockers and set(episodes) == expected,
        "expected_episodes": sorted(expected),
        "episodes": episodes,
        "seasons": seasons,
        "video_count": int(hlink_episodes.get("row_count") or 0),
        "episode_count": len(episodes),
        "missing_episodes": missing,
        "unexpected_episodes": unexpected,
        "unmatched_count": int(hlink_episodes.get("unmatched_count") or 0),
        "unmatched_sample": hlink_episodes.get("unmatched_sample", []) if isinstance(hlink_episodes.get("unmatched_sample"), list) else [],
        "duplicate_episode_pairs": duplicate_pairs,
        "blockers": sorted(set(blockers)),
        "warnings": sorted(set(warnings)),
    }


def _hlink_episode_map(hlink_root: str) -> Dict[str, object]:
    root = Path(hlink_root)
    if not root.exists():
        return {"seasons": [], "rows": [], "unmatched_count": 0, "unmatched_sample": [], "duplicate_episode_pairs": []}
    rows: List[Dict[str, object]] = []
    unmatched: List[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or not is_video_file(path):
            continue
        rel = str(path.relative_to(root))
        signal = episode_signal([rel])
        season = _season_number_from_relative_path(rel, signal.seasons)
        episodes = [int(item) for item in signal.episodes if int(item) > 0]
        if not season or not episodes:
            unmatched.append(str(path))
            continue
        for episode in episodes:
            rows.append({"path": str(path), "season": season, "episode": episode})

    season_rows: Dict[int, List[Dict[str, object]]] = {}
    for row in rows:
        season_rows.setdefault(int(row["season"]), []).append(row)
    duplicate_pairs: List[Dict[str, object]] = []
    seasons = []
    for season, items in sorted(season_rows.items()):
        counts: Dict[int, int] = {}
        for item in items:
            episode = int(item["episode"])
            counts[episode] = counts.get(episode, 0) + 1
        duplicate_pairs.extend({"season": season, "episode": episode, "count": count} for episode, count in sorted(counts.items()) if count > 1)
        seasons.append(
            {
                "season": season,
                "video_count": len(items),
                "episode_count": len(counts),
                "episodes": sorted(counts),
                "sample_files": [str(item.get("path") or "") for item in items[:8]],
            }
        )
    return {
        "seasons": seasons,
        "rows": rows[:300],
        "row_count": len(rows),
        "unmatched_count": len(unmatched),
        "unmatched_sample": unmatched[:20],
        "duplicate_episode_pairs": duplicate_pairs[:50],
    }


def _normalize_hlink_source_multiseason_specs(
    season_specs: Sequence[Dict[str, object]],
    default_required_prefix: str = "",
) -> Tuple[List[Dict[str, object]], List[str]]:
    blockers: List[str] = []
    rows: List[Dict[str, object]] = []
    seen: Set[int] = set()
    for raw in season_specs:
        if not isinstance(raw, dict):
            blockers.append("season_spec_invalid")
            continue
        try:
            season = int(raw.get("season") if raw.get("season") is not None else -1)
            expected_episode_count = int(raw.get("expected_episode_count") or raw.get("episode_count") or 0)
            expected_episode_min = int(raw.get("expected_episode_min") or raw.get("episode_min") or 0)
            expected_episode_max = int(raw.get("expected_episode_max") or raw.get("episode_max") or 0)
            expected_episodes = sorted({int(item) for item in raw.get("expected_episodes", []) if int(item) > 0}) if isinstance(raw.get("expected_episodes"), list) else []
        except (TypeError, ValueError):
            blockers.append("season_spec_invalid")
            continue
        strm_root = str(raw.get("strm_root") or raw.get("root") or "").strip()
        required_target_prefix = str(raw.get("required_target_prefix") or raw.get("target_prefix") or default_required_prefix or "").strip()
        source_paths = _unique_paths(raw.get("source_paths") if isinstance(raw.get("source_paths"), list) else [])
        if season < 0:
            blockers.append("season_spec_season_required")
        if season in seen:
            blockers.append("season_spec_duplicate_season")
        if not strm_root:
            blockers.append("season_spec_strm_root_required")
        if expected_episodes:
            if not expected_episode_count:
                expected_episode_count = len(expected_episodes)
            if not expected_episode_min:
                expected_episode_min = min(expected_episodes)
            if not expected_episode_max:
                expected_episode_max = max(expected_episodes)
        elif not (expected_episode_count and expected_episode_min and expected_episode_max):
            blockers.append("season_spec_episode_range_required")
        elif expected_episode_max < expected_episode_min:
            blockers.append("season_spec_episode_range_invalid")
        elif expected_episode_max - expected_episode_min + 1 < expected_episode_count:
            blockers.append("season_spec_episode_range_invalid")
        rows.append(
            {
                "season": season,
                "strm_root": strm_root,
                "required_target_prefix": required_target_prefix,
                "expected_episode_count": expected_episode_count,
                "expected_episode_min": expected_episode_min,
                "expected_episode_max": expected_episode_max,
                "expected_episodes": expected_episodes or list(range(expected_episode_min, expected_episode_max + 1)),
                "source_paths": source_paths,
            }
        )
        seen.add(season)
    return rows, sorted(set(blockers))


def _explicit_source_path_checks(specs: Sequence[Dict[str, object]], source_root: str) -> Dict[str, object]:
    blockers: List[str] = []
    warnings: List[str] = []
    rows: List[Dict[str, object]] = []
    seen_inodes: Set[str] = set()
    source_root_path = Path(source_root)
    for spec in specs:
        season = int(spec.get("season") or 0)
        for source_path in spec.get("source_paths", []) if isinstance(spec.get("source_paths"), list) else []:
            path = Path(str(source_path or ""))
            row: Dict[str, object] = {"season": season, "path": str(path)}
            if not path.exists():
                row.update({"exists": False, "video": False, "inode": ""})
                blockers.append("season_source_path_missing")
                rows.append(row)
                continue
            if not path.is_file():
                row.update({"exists": True, "video": False, "inode": ""})
                blockers.append("season_source_path_not_file")
                rows.append(row)
                continue
            try:
                stat = path.stat()
            except OSError:
                row.update({"exists": True, "video": is_video_file(path), "inode": ""})
                blockers.append("season_source_path_stat_failed")
                rows.append(row)
                continue
            inode = _inode_key(stat.st_dev, stat.st_ino)
            inside_source = _path_is_same_or_inside(str(path), str(source_root_path)) if source_root else False
            row.update(
                {
                    "exists": True,
                    "video": is_video_file(path),
                    "size_bytes": stat.st_size,
                    "inode": inode,
                    "inside_source_root": inside_source,
                }
            )
            if not is_video_file(path):
                blockers.append("season_source_path_not_video")
            if source_root and not inside_source:
                blockers.append("season_source_path_outside_source_root")
            if inode in seen_inodes:
                warnings.append("season_source_path_duplicate_inode")
            if inode:
                seen_inodes.add(inode)
            rows.append(row)
    return {
        "ok": not blockers,
        "paths": rows,
        "video_count": sum(1 for row in rows if row.get("video")),
        "inodes": sorted(seen_inodes),
        "blockers": sorted(set(blockers)),
        "warnings": sorted(set(warnings)),
    }


def _source_video_coverage(
    source_check: Dict[str, object],
    hlink_check: Dict[str, object],
    explicit_source: Dict[str, object],
) -> Dict[str, object]:
    source_rows = source_check.get("inodes") if isinstance(source_check.get("inodes"), list) else []
    hlink_rows = hlink_check.get("inodes") if isinstance(hlink_check.get("inodes"), list) else []
    source_by_inode = {
        _inode_key(int(row.get("device") or 0), int(row.get("inode") or 0)): row
        for row in source_rows
        if isinstance(row, dict)
    }
    hlink_inodes = {
        _inode_key(int(row.get("device") or 0), int(row.get("inode") or 0))
        for row in hlink_rows
        if isinstance(row, dict)
    }
    explicit_inodes = set(explicit_source.get("inodes") if isinstance(explicit_source.get("inodes"), list) else [])
    covered = {inode for inode in set(source_by_inode) if inode in hlink_inodes or inode in explicit_inodes}
    missing = sorted(set(source_by_inode) - covered)
    missing_hlink = sorted(hlink_inodes - set(source_by_inode))
    return {
        "complete": bool(source_by_inode) and not missing,
        "hlink_complete": bool(hlink_inodes) and not missing_hlink,
        "source_video_count": len(source_by_inode),
        "covered_source_video_count": len(covered),
        "missing_source_video_count": len(missing),
        "source_video_inodes": sorted(source_by_inode),
        "covered_source_video_inodes": sorted(covered),
        "hlink_video_inodes": sorted(hlink_inodes),
        "explicit_source_inodes": sorted(explicit_inodes),
        "linked_hlink_video_count": len(hlink_inodes.intersection(set(source_by_inode))),
        "missing_source_video_sample": [str(source_by_inode[key].get("path") or "") for key in missing[:10]],
        "missing_hlink_video_sample": [
            str(row.get("path") or "")
            for row in hlink_rows
            if isinstance(row, dict) and _inode_key(int(row.get("device") or 0), int(row.get("inode") or 0)) in missing_hlink
        ][:10],
    }


def _qb_expected_hash_source_check(
    qb_base_url: str,
    qb_user: str,
    qb_pass: str,
    expected_hashes: Sequence[str],
    source_root: str,
    aliases: Dict[str, str],
    min_seed_days: int = 7,
    timeout: int = 20,
) -> Dict[str, object]:
    blockers: List[str] = []
    warnings: List[str] = []
    hashes = _normalize_full_hashes(expected_hashes)
    if not qb_base_url:
        return {
            "configured": False,
            "matched_count": 0,
            "matches": [],
            "missing_hashes": hashes,
            "video_inodes": [],
            "blockers": ["qb_base_url_required"],
            "warnings": [],
        }
    try:
        client = QBClient(qb_base_url, qb_user, qb_pass, timeout=timeout)
        client.login()
        torrents = client.torrents()
    except Exception as exc:  # pragma: no cover - exercised by integration
        return {
            "configured": True,
            "error": f"{type(exc).__name__}:{exc}",
            "matched_count": 0,
            "matches": [],
            "missing_hashes": hashes,
            "video_inodes": [],
            "blockers": ["qb_torrent_check_failed"],
            "warnings": [],
        }

    by_hash = {str(item.get("hash") or "").lower(): item for item in torrents if str(item.get("hash") or "")}
    source_variants = _path_variants(source_root, aliases)
    matches: List[Dict[str, object]] = []
    missing: List[str] = []
    video_inodes: Set[str] = set()
    for expected_hash in hashes:
        torrent = by_hash.get(expected_hash.lower())
        if not torrent:
            missing.append(expected_hash)
            continue
        try:
            files = client.torrent_files(str(torrent.get("hash") or ""))
        except Exception:
            files = []
            warnings.append("qb_torrent_files_unavailable")
        row = _qb_expected_source_match_row(torrent, files, aliases)
        matches.append(row)
        video_inodes.update(str(inode) for inode in row.get("video_inodes", []) if str(inode))
        content_variants = _path_variants(str(torrent.get("content_path") or ""), aliases)
        host_content_root = str(row.get("host_content_root") or row.get("host_content_path") or "")
        if host_content_root:
            content_variants.update(_path_variants(host_content_root, aliases))
        if source_variants and not content_variants.intersection(source_variants):
            blockers.append("qb_content_path_mismatch")
        if float(row.get("progress") or 0.0) < 0.999:
            blockers.append("qb_torrent_not_complete")
        if min_seed_days and float(row.get("seed_days") or 0.0) < min_seed_days:
            blockers.append("qb_seed_days_below_minimum")
    if missing:
        blockers.append("qb_torrent_not_found")
    if len(matches) != len(hashes):
        blockers.append("qb_hash_match_count_mismatch")
    return {
        "configured": True,
        "scanned_count": len(torrents),
        "matched_count": len(matches),
        "hashes": hashes,
        "missing_hashes": missing,
        "matches": matches,
        "video_inodes": sorted(video_inodes),
        "blockers": sorted(set(blockers)),
        "warnings": sorted(set(warnings)),
    }


def _qb_expected_hash_absence_check(
    qb_base_url: str,
    qb_user: str,
    qb_pass: str,
    expected_hashes: Sequence[str],
    timeout: int = 20,
) -> Dict[str, object]:
    blockers: List[str] = []
    hashes = _normalize_full_hashes(expected_hashes)
    if not qb_base_url:
        return {
            "configured": False,
            "hashes": hashes,
            "present_hashes": [],
            "blockers": ["qb_base_url_required"],
            "warnings": [],
        }
    try:
        client = QBClient(qb_base_url, qb_user, qb_pass, timeout=timeout)
        client.login()
        torrents = client.torrents()
    except Exception as exc:  # pragma: no cover - exercised by integration
        return {
            "configured": True,
            "error": f"{type(exc).__name__}:{exc}",
            "hashes": hashes,
            "present_hashes": [],
            "blockers": ["qb_torrent_check_failed"],
            "warnings": [],
        }
    present = sorted(
        str(item.get("hash") or "").lower()
        for item in torrents
        if str(item.get("hash") or "").lower() in set(hashes)
    )
    if present:
        blockers.append("qb_expected_hash_still_present")
    return {
        "configured": True,
        "scanned_count": len(torrents),
        "hashes": hashes,
        "present_hashes": present,
        "blockers": sorted(set(blockers)),
        "warnings": [],
    }


def _qb_expected_source_match_row(
    torrent: Dict[str, object],
    files: Sequence[Dict[str, object]],
    aliases: Dict[str, str],
) -> Dict[str, object]:
    row = _precise_qb_match_row(torrent, [])
    content_path = str(torrent.get("content_path") or "").rstrip("/")
    host_content_path = _map_path(content_path, aliases) if content_path else ""
    host_paths = _qb_file_host_paths(torrent, files, aliases)
    video_inodes: Set[str] = set()
    video_paths: List[str] = []
    for host_path in host_paths:
        path = Path(host_path)
        if not path.is_file() or not is_video_file(path):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        video_inodes.add(_inode_key(stat.st_dev, stat.st_ino))
        if len(video_paths) < 12:
            video_paths.append(str(path))
    row.update(
        {
            "host_content_path": host_content_path,
            "host_content_root": _host_content_root_dict(torrent, aliases),
            "host_file_count": len(host_paths),
            "video_file_count": len(video_inodes),
            "video_inodes": sorted(video_inodes),
            "video_files_sample": video_paths,
        }
    )
    return row


def _host_content_root_dict(torrent: Dict[str, object], aliases: Dict[str, str]) -> str:
    content_path = str(torrent.get("content_path") or "").rstrip("/")
    save_path = str(torrent.get("save_path") or "").rstrip("/")
    name = str(torrent.get("name") or "").strip("/")
    root = content_path
    host_root = _map_path(root, aliases) if root else ""
    if root and _looks_like_single_video_content(host_root):
        root = str(PurePosixPath(root).parent)
    if not root and save_path and name:
        root = str(PurePosixPath(save_path) / name)
    return _map_path(root, aliases) if root else ""


def _normalize_full_hashes(values: Sequence[object]) -> List[str]:
    result: List[str] = []
    for value in values:
        for token in str(value or "").replace(",", "|").split("|"):
            cleaned = token.strip().lower()
            if cleaned and cleaned not in result:
                result.append(cleaned)
    return result


def _int_list(values: Sequence[object]) -> List[int]:
    return sorted({int(item) for item in values if isinstance(item, int) and int(item) > 0})


def _season_number_from_relative_path(rel_path: str, signal_seasons: Sequence[int]) -> int:
    seasons = sorted({int(item) for item in signal_seasons if int(item) > 0})
    if len(seasons) == 1:
        return seasons[0]
    normalized = str(rel_path or "").replace("\\", "/")
    patterns = [
        re.compile(r"(?i)(?:^|/)Season[ ._-]*(\d{1,2})(?:/|$)"),
        re.compile(r"(?i)(?:^|/)S(\d{1,2})(?:/|$)"),
        re.compile(r"第\s*(\d{1,2})\s*季"),
    ]
    for pattern in patterns:
        match = pattern.search(normalized)
        if match:
            return int(match.group(1))
    return seasons[0] if seasons else 0


def _verify_after_execute(
    preview: Dict[str, object],
    qb_base_url: str,
    qb_user: str,
    qb_pass: str,
    aliases: Dict[str, str],
) -> Dict[str, object]:
    blockers: List[str] = []
    hlink = preview.get("hlink") if isinstance(preview.get("hlink"), dict) else {}
    expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
    strm_report = preview.get("strm") if isinstance(preview.get("strm"), dict) else {}
    strm_roots = [root.get("path") for root in strm_report.get("strm", {}).get("roots", [])] if isinstance(strm_report.get("strm"), dict) else []
    strm_verify = verify_strm_paths(
        str(preview.get("title") or ""),
        [str(path) for path in strm_roots if path],
        expected_episode_count=int(expected.get("episode_count") or 0),
        expected_episode_min=int(expected.get("episode_min") or 0),
        expected_episode_max=int(expected.get("episode_max") or 0),
        required_target_prefix=str(expected.get("required_target_prefix") or ""),
        forbidden_target_prefixes=expected.get("forbidden_target_prefixes") if isinstance(expected.get("forbidden_target_prefixes"), list) else [],
    )
    if not strm_verify.get("ok"):
        blockers.extend(str(blocker) for blocker in strm_verify.get("blockers", []) if blocker)
    if Path(str(hlink.get("path") or "")).exists():
        blockers.append("hlink_root_still_exists")
    filesystem = preview.get("filesystem") if isinstance(preview.get("filesystem"), dict) else {}
    source_roots = filesystem.get("source_roots") if isinstance(filesystem.get("source_roots"), list) else []
    source_checks = []
    for item in source_roots:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        if not path:
            continue
        check = _source_root_check(path)
        source_checks.append(check)
        if int(check.get("video_count") or 0) > 0:
            blockers.append("source_root_still_contains_video_files")
    qb_hashes = set(str(item) for item in (preview.get("qbittorrent", {}) or {}).get("hashes", []) if str(item)) if isinstance(preview.get("qbittorrent"), dict) else set()
    remaining = []
    try:
        for item in fetch_qb_evidence(qb_base_url, qb_user, qb_pass):
            if item.hash in qb_hashes:
                remaining.append(_qb_evidence_row(item, str(hlink.get("path") or ""), aliases))
    except Exception as exc:  # pragma: no cover - exercised by integration
        blockers.append("qb_verify_failed")
        remaining.append({"error": f"{type(exc).__name__}:{exc}"})
    if remaining:
        blockers.append("qb_torrent_still_present")
    return {
        "ok": not blockers,
        "strm": strm_verify,
        "hlink_exists": Path(str(hlink.get("path") or "")).exists(),
        "source_roots": source_checks,
        "qb_remaining": remaining,
        "blockers": sorted(set(blockers)),
    }


def _hlink_root_check(hlink_root: str) -> Dict[str, object]:
    root = Path(hlink_root)
    if not root.exists():
        return {"path": hlink_root, "exists": False, "video_count": 0, "file_count": 0, "episodes": [], "sample_files": []}
    files = [item for item in root.rglob("*") if item.is_file()]
    videos = [item for item in files if is_video_file(item)]
    signal = episode_signal(str(item.relative_to(root)) for item in videos)
    inode_rows = []
    for item in videos:
        try:
            stat = item.stat()
        except OSError:
            continue
        inode_rows.append({"path": str(item), "device": stat.st_dev, "inode": stat.st_ino, "size_bytes": stat.st_size})
    return {
        "path": hlink_root,
        "exists": True,
        "file_count": len(files),
        "video_count": len(videos),
        "non_video_count": len(files) - len(videos),
        "episodes": signal.episodes,
        "seasons": signal.seasons,
        "total_bytes": sum(int(row["size_bytes"]) for row in inode_rows),
        "sample_files": [str(item) for item in videos[:8]],
        "inodes": inode_rows,
    }


def _source_root_check(source_root: str) -> Dict[str, object]:
    root = Path(source_root)
    if not root.exists():
        return {"path": source_root, "exists": False, "narrow": False, "video_count": 0, "file_count": 0, "episodes": [], "sample_files": [], "inodes": []}
    files = [root] if root.is_file() else [item for item in root.rglob("*") if item.is_file()]
    videos = [item for item in files if is_video_file(item)]
    signal = episode_signal(item.name if root.is_file() else str(item.relative_to(root)) for item in videos)
    inode_rows = []
    for item in videos:
        try:
            stat = item.stat()
        except OSError:
            continue
        inode_rows.append({"path": str(item), "device": stat.st_dev, "inode": stat.st_ino, "size_bytes": stat.st_size})
    return {
        "path": source_root,
        "exists": True,
        "narrow": _is_narrow_source_root(root),
        "file_count": len(files),
        "video_count": len(videos),
        "non_video_count": len(files) - len(videos),
        "episodes": signal.episodes,
        "seasons": signal.seasons,
        "total_bytes": sum(int(row["size_bytes"]) for row in inode_rows),
        "sample_files": [str(item) for item in videos[:8]],
        "inodes": inode_rows,
    }


def _filesystem_series_from_hlink(title: str, hlink_root: str, hlink_check: Dict[str, object]) -> FileSystemSeries:
    signal = EpisodeSignal(
        seasons=[int(item) for item in hlink_check.get("seasons", []) if int(item) > 0] if isinstance(hlink_check.get("seasons"), list) else [],
        episodes=[int(item) for item in hlink_check.get("episodes", []) if int(item) > 0] if isinstance(hlink_check.get("episodes"), list) else [],
    )
    return FileSystemSeries(
        title=title or Path(hlink_root).name,
        path=hlink_root,
        size_bytes=int(hlink_check.get("total_bytes") or 0),
        video_count=int(hlink_check.get("video_count") or 0),
        latest_mtime=0,
        age_days=999,
        signal=signal,
    )


def _inode_qb_matches(
    torrents: Iterable[object],
    hlink_check: Dict[str, object],
    aliases: Dict[str, str],
    seen_hashes: Set[str],
) -> List[Dict[str, object]]:
    wanted = {
        (int(row.get("device") or 0), int(row.get("inode") or 0))
        for row in hlink_check.get("inodes", [])
        if isinstance(row, dict)
    }
    if not wanted:
        return []
    rows = []
    for torrent in torrents:
        torrent_hash = str(getattr(torrent, "hash", "") or "")
        if torrent_hash in seen_hashes:
            continue
        host_root = _host_content_root(torrent, aliases)
        if not host_root:
            continue
        try:
            for file_path in Path(host_root).rglob("*"):
                if not file_path.is_file() or not is_video_file(file_path):
                    continue
                stat = file_path.stat()
                if (stat.st_dev, stat.st_ino) in wanted:
                    rows.append(_qb_evidence_row(torrent, str(hlink_check.get("path") or ""), aliases))
                    seen_hashes.add(torrent_hash)
                    break
        except OSError:
            continue
    return rows


def _matches_cover_hlink(matches: Sequence[Dict[str, object]], hlink_check: Dict[str, object]) -> bool:
    if not matches:
        return False
    source_checks = [_source_match_check(row, hlink_check) for row in matches]
    return bool(_hlink_source_coverage(source_checks, hlink_check).get("complete"))


def _prefer_linked_qb_matches(matches: Sequence[Dict[str, object]], hlink_check: Dict[str, object]) -> List[Dict[str, object]]:
    pairs = [(row, _source_match_check(row, hlink_check)) for row in matches]
    linked = [(row, check) for row, check in pairs if _linked_hlink_video_count(check) > 0]
    if not linked:
        return list(matches)
    return [row for row, _check in linked]


def _linked_hlink_video_count(check: Dict[str, object]) -> int:
    if check.get("linked_hlink_video_count") is not None:
        return int(check.get("linked_hlink_video_count") or 0)
    linked_inodes = check.get("linked_hlink_inodes")
    if isinstance(linked_inodes, list):
        return len([inode for inode in linked_inodes if inode])
    return 0


def _precise_qb_file_inode_matches(
    qb_base_url: str,
    qb_user: str,
    qb_pass: str,
    hlink_check: Dict[str, object],
    aliases: Dict[str, str],
) -> Dict[str, object]:
    wanted = {
        (int(row.get("device") or 0), int(row.get("inode") or 0))
        for row in hlink_check.get("inodes", [])
        if isinstance(row, dict)
    }
    if not wanted:
        return {"scanned_count": 0, "matches": []}
    client = QBClient(qb_base_url, qb_user, qb_pass)
    client.login()
    torrents = client.torrents()
    rows: List[Dict[str, object]] = []
    for torrent in torrents:
        linked_files: List[Dict[str, object]] = []
        torrent_hash = str(torrent.get("hash") or "")
        try:
            files = client.torrent_files(torrent_hash)
        except Exception:
            files = []
        for host_path in _qb_file_host_paths(torrent, files, aliases):
            path = Path(host_path)
            if not path.is_file() or not is_video_file(path):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if (stat.st_dev, stat.st_ino) not in wanted:
                continue
            linked_files.append(
                {
                    "path": str(path),
                    "inode": _inode_key(stat.st_dev, stat.st_ino),
                    "size_bytes": stat.st_size,
                }
            )
        if not linked_files:
            continue
        rows.append(_precise_qb_match_row(torrent, linked_files))
    return {"scanned_count": len(torrents), "matches": rows}


def _qb_file_host_paths(torrent: Dict[str, object], files: Sequence[Dict[str, object]], aliases: Dict[str, str]) -> List[str]:
    save_path = str(torrent.get("save_path") or "").rstrip("/")
    content_path = str(torrent.get("content_path") or "").rstrip("/")
    paths: List[str] = []
    if files:
        roots = _unique_paths(
            [
                content_path,
                str(PurePosixPath(content_path).parent) if content_path else "",
                save_path,
            ]
        )
        for item in files:
            rel_path = str(item.get("name") or "").strip("/")
            if not rel_path:
                continue
            for root in roots:
                paths.append(_map_path(str(PurePosixPath(root) / rel_path), aliases))
            if not roots:
                paths.append(_map_path(rel_path, aliases))
        return _unique_paths(paths)
    if content_path and Path(_map_path(content_path, aliases)).suffix:
        paths.append(_map_path(content_path, aliases))
    return paths


def _precise_qb_match_row(torrent: Dict[str, object], linked_files: Sequence[Dict[str, object]]) -> Dict[str, object]:
    seeding_seconds = int(torrent.get("seeding_time") or 0)
    torrent_hash = str(torrent.get("hash") or "")
    return {
        "name": str(torrent.get("name") or ""),
        "hash": torrent_hash,
        "hash_prefix": torrent_hash[:12],
        "state": str(torrent.get("state") or ""),
        "progress": float(torrent.get("progress") or 0.0),
        "seed_days": seeding_seconds / 86400.0,
        "size_bytes": int(torrent.get("size") or torrent.get("total_size") or 0),
        "save_path": str(torrent.get("save_path") or ""),
        "content_path": str(torrent.get("content_path") or ""),
        "host_content_path": "",
        "host_content_root": "",
        "linked_hlink_video_count": len(linked_files),
        "linked_hlink_inodes": sorted({str(item.get("inode") or "") for item in linked_files if item.get("inode")}),
        "linked_files_sample": list(linked_files[:10]),
    }


def _precise_qb_source_check(match: Dict[str, object]) -> Dict[str, object]:
    return {
        "path": str(match.get("content_path") or match.get("save_path") or ""),
        "hash_prefix": match.get("hash_prefix", ""),
        "exists": True,
        "kind": "qb_file_list",
        "blocked": True,
        "reason": "qb_file_list_contains_hlink_inode",
        "video_count": int(match.get("linked_hlink_video_count") or 0),
        "linked_hlink_video_count": int(match.get("linked_hlink_video_count") or 0),
        "linked_hlink_inodes": match.get("linked_hlink_inodes", []) if isinstance(match.get("linked_hlink_inodes"), list) else [],
        "linked_files_sample": match.get("linked_files_sample", []) if isinstance(match.get("linked_files_sample"), list) else [],
        "unlinked_video_sample": [],
    }


def _qb_source_path_matches(
    qb_base_url: str,
    qb_user: str,
    qb_pass: str,
    source_root: str,
    aliases: Dict[str, str],
) -> Dict[str, object]:
    rows: List[Dict[str, object]] = []
    source_variants = _path_variants(source_root, aliases)
    torrents = fetch_qb_evidence(qb_base_url, qb_user, qb_pass)
    for torrent in torrents:
        content_path = str(getattr(torrent, "content_path", "") or "")
        if not content_path:
            continue
        content_variants = _path_variants(content_path, aliases)
        if not any(_path_is_same_or_inside(candidate, root) for root in source_variants for candidate in content_variants):
            continue
        row = _qb_evidence_row(torrent, source_root, aliases)
        row["match_reason"] = "content_path_matches_source_root"
        rows.append(row)
    return {"scanned_count": len(torrents), "matches": rows}


def _merge_qb_match_rows(matches: Sequence[Dict[str, object]]) -> List[Dict[str, object]]:
    merged: Dict[str, Dict[str, object]] = {}
    for row in matches:
        key = str(row.get("hash") or row.get("name") or json.dumps(row, sort_keys=True, ensure_ascii=False))
        if key not in merged:
            merged[key] = dict(row)
            continue
        existing = merged[key]
        reasons = {str(existing.get("match_reason") or "")}
        reasons.add(str(row.get("match_reason") or "inode_matches_source_root"))
        existing["match_reason"] = ",".join(sorted(reason for reason in reasons if reason))
    return list(merged.values())


def _candidate_torrents_for_inode_check(torrents: Iterable[object], series: FileSystemSeries) -> List[object]:
    wanted = _title_token_set(series.title)
    series_size = int(series.size_bytes or 0)
    candidates = []
    for torrent in torrents:
        text = " ".join(
            [
                str(getattr(torrent, "name", "") or ""),
                str(getattr(torrent, "content_path", "") or ""),
                str(getattr(torrent, "save_path", "") or ""),
            ]
        )
        tokens = _title_token_set(text)
        torrent_size = int(getattr(torrent, "size_bytes", 0) or 0)
        if wanted and wanted.intersection(tokens):
            candidates.append(torrent)
        elif series_size >= MIN_SIZE_ONLY_INODE_MATCH_BYTES and torrent_size == series_size:
            candidates.append(torrent)
    return candidates


def _title_token_set(value: str) -> Set[str]:
    import re

    tokens = set()
    for token in re.findall(r"[a-z]+|[0-9]+|[\u4e00-\u9fff]+", str(value).casefold()):
        if len(token) > 1 or re.search(r"[\u4e00-\u9fff]", token):
            tokens.add(token)
    return tokens


def _qb_evidence_row(torrent: object, hlink_root: str, aliases: Dict[str, str]) -> Dict[str, object]:
    content_path = str(getattr(torrent, "content_path", "") or "")
    host_content_path = _map_path(content_path, aliases) if content_path else ""
    host_root = _host_content_root(torrent, aliases)
    return {
        "name": str(getattr(torrent, "name", "") or ""),
        "hash": str(getattr(torrent, "hash", "") or ""),
        "hash_prefix": str(getattr(torrent, "hash", "") or "")[:12],
        "state": str(getattr(torrent, "state", "") or ""),
        "progress": float(getattr(torrent, "progress", 0.0) or 0.0),
        "seed_days": float(getattr(torrent, "seed_days", 0.0) or 0.0),
        "size_bytes": int(getattr(torrent, "size_bytes", 0) or 0),
        "save_path": str(getattr(torrent, "save_path", "") or ""),
        "content_path": content_path,
        "host_content_path": host_content_path,
        "host_content_root": host_root,
        "hlink_root": hlink_root,
    }


def _source_match_check(match: Dict[str, object], hlink_check: Dict[str, object]) -> Dict[str, object]:
    content_path = str(match.get("host_content_path") or match.get("host_content_root") or "")
    wanted = {
        (int(row.get("device") or 0), int(row.get("inode") or 0))
        for row in hlink_check.get("inodes", [])
        if isinstance(row, dict)
    }
    path = Path(content_path)
    if not content_path:
        return {"path": content_path, "hash_prefix": match.get("hash_prefix", ""), "exists": False, "blocked": True, "reason": "source_content_path_empty", "linked_hlink_inodes": []}
    if not path.exists():
        return {"path": content_path, "hash_prefix": match.get("hash_prefix", ""), "exists": False, "blocked": True, "reason": "source_content_path_missing", "linked_hlink_inodes": []}
    if path.is_file():
        try:
            stat = path.stat()
        except OSError:
            return {"path": content_path, "hash_prefix": match.get("hash_prefix", ""), "exists": True, "blocked": True, "reason": "source_content_stat_failed", "linked_hlink_inodes": []}
        linked = (stat.st_dev, stat.st_ino) in wanted
        linked_inode = _inode_key(stat.st_dev, stat.st_ino) if linked else ""
        return {
            "path": content_path,
            "hash_prefix": match.get("hash_prefix", ""),
            "exists": True,
            "kind": "file",
            "blocked": not (is_video_file(path) and linked),
            "video_count": 1 if is_video_file(path) else 0,
            "linked_hlink_video_count": 1 if linked else 0,
            "linked_hlink_inodes": [linked_inode] if linked_inode else [],
            "unlinked_video_sample": [] if linked else [content_path],
        }
    files = [item for item in path.rglob("*") if item.is_file() and is_video_file(item)]
    linked = 0
    linked_inodes: Set[str] = set()
    unlinked_sample: List[str] = []
    for item in files:
        try:
            stat = item.stat()
        except OSError:
            continue
        if (stat.st_dev, stat.st_ino) in wanted:
            linked += 1
            linked_inodes.add(_inode_key(stat.st_dev, stat.st_ino))
        elif len(unlinked_sample) < 10:
            unlinked_sample.append(str(item))
    blocked = not files or bool(unlinked_sample) or linked != len(files)
    return {
        "path": content_path,
        "hash_prefix": match.get("hash_prefix", ""),
        "exists": True,
        "kind": "directory",
        "blocked": blocked,
        "video_count": len(files),
        "linked_hlink_video_count": linked,
        "linked_hlink_inodes": sorted(linked_inodes),
        "unlinked_video_sample": unlinked_sample,
    }


def _hlink_source_coverage(source_checks: Sequence[Dict[str, object]], hlink_check: Dict[str, object]) -> Dict[str, object]:
    wanted_rows = {}
    for row in hlink_check.get("inodes", []):
        if not isinstance(row, dict):
            continue
        key = _inode_key(int(row.get("device") or 0), int(row.get("inode") or 0))
        if key:
            wanted_rows[key] = row
    linked = {
        str(inode)
        for check in source_checks
        for inode in (check.get("linked_hlink_inodes", []) if isinstance(check.get("linked_hlink_inodes"), list) else [])
        if str(inode)
    }
    missing = sorted(set(wanted_rows) - linked)
    return {
        "complete": bool(wanted_rows) and not missing,
        "hlink_video_count": int(hlink_check.get("video_count") or 0),
        "hlink_inode_count": len(wanted_rows),
        "linked_hlink_inode_count": len(set(wanted_rows).intersection(linked)),
        "missing_hlink_inode_count": len(missing),
        "missing_hlink_video_sample": [str(wanted_rows[key].get("path") or "") for key in missing[:10]],
    }


def _inode_key(device: int, inode: int) -> str:
    return f"{int(device)}:{int(inode)}" if device and inode else ""


def _host_content_root(torrent: object, aliases: Dict[str, str]) -> str:
    content_path = str(getattr(torrent, "content_path", "") or "").rstrip("/")
    save_path = str(getattr(torrent, "save_path", "") or "").rstrip("/")
    name = str(getattr(torrent, "name", "") or "").strip("/")
    root = content_path
    host_root = _map_path(root, aliases) if root else ""
    if root and _looks_like_single_video_content(host_root):
        root = str(PurePosixPath(root).parent)
    if not root and save_path and name:
        root = str(PurePosixPath(save_path) / name)
    return _map_path(root, aliases) if root else ""


def _looks_like_single_video_content(host_path: str) -> bool:
    path = Path(host_path)
    if path.is_file():
        return is_video_file(path)
    if path.exists():
        return False
    return path.suffix.lower() in {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".wmv", ".flv", ".webm", ".rmvb"}


def _remove_hlink_root(hlink_root: str) -> Dict[str, object]:
    root = Path(hlink_root)
    if not root.exists():
        return {"path": hlink_root, "ok": True, "already_missing": True}
    if not _is_narrow_hlink_root(root):
        return {"path": hlink_root, "ok": False, "error": "hlink_root_not_narrow"}
    try:
        shutil.rmtree(root)
    except OSError as exc:
        return {"path": hlink_root, "ok": False, "error": f"{type(exc).__name__}:{exc}"}
    return {"path": hlink_root, "ok": not root.exists()}


def _remove_source_root(source_root: str) -> Dict[str, object]:
    root = Path(source_root)
    if not root.exists():
        return {"path": source_root, "ok": True, "already_missing": True}
    if not _is_narrow_source_root(root):
        return {"path": source_root, "ok": False, "error": "source_root_not_narrow"}
    try:
        if root.is_file():
            if not is_video_file(root):
                return {"path": source_root, "ok": False, "error": "source_file_not_video"}
            root.unlink()
        else:
            shutil.rmtree(root)
    except OSError as exc:
        return {"path": source_root, "ok": False, "error": f"{type(exc).__name__}:{exc}"}
    return {"path": source_root, "ok": not root.exists()}


def _remove_explicit_source_files(source_paths: Sequence[str], source_root: str) -> Dict[str, object]:
    root = Path(source_root)
    blockers: List[str] = []
    rows: List[Dict[str, object]] = []
    unique_paths = _unique_paths(source_paths)
    if not unique_paths:
        blockers.append("source_path_required")
    if not root.exists():
        blockers.append("source_root_missing")
    if root.exists() and not _is_narrow_source_root(root):
        blockers.append("source_root_not_narrow")

    for source_path in unique_paths:
        path = Path(source_path)
        row: Dict[str, object] = {"path": str(path)}
        if not path.exists():
            row.update({"ok": True, "already_missing": True})
            rows.append(row)
            continue
        if not path.is_file():
            blockers.append("source_path_not_file")
            row.update({"ok": False, "error": "source_path_not_file"})
            rows.append(row)
            continue
        if not is_video_file(path):
            blockers.append("source_path_not_video")
            row.update({"ok": False, "error": "source_path_not_video"})
            rows.append(row)
            continue
        if source_root and not _path_is_same_or_inside(str(path), str(root)):
            blockers.append("source_path_outside_source_root")
            row.update({"ok": False, "error": "source_path_outside_source_root"})
            rows.append(row)
            continue
        rows.append(row)

    if blockers:
        return {"ok": False, "source_root": source_root, "files": rows, "blockers": sorted(set(blockers))}

    for row in rows:
        path = Path(str(row.get("path") or ""))
        if row.get("already_missing"):
            continue
        try:
            stat = path.stat()
            path.unlink()
            row.update({"ok": not path.exists(), "size_bytes": stat.st_size, "inode": _inode_key(stat.st_dev, stat.st_ino)})
        except OSError as exc:
            row.update({"ok": False, "error": f"{type(exc).__name__}:{exc}"})
            blockers.append("source_file_delete_failed")

    try:
        if root.exists() and root.is_dir() and not any(root.iterdir()):
            root.rmdir()
    except OSError:
        pass

    return {"ok": not blockers and all(bool(row.get("ok")) for row in rows), "source_root": source_root, "files": rows, "blockers": sorted(set(blockers))}


def _is_narrow_hlink_root(path: Path) -> bool:
    name = path.name.strip()
    if not name or name in {"TV", "Movies", "Movie", "hlink", "downloads", "download"}:
        return False
    return len(path.parts) >= 4


def _is_narrow_source_root(path: Path) -> bool:
    name = path.name.strip()
    if not name or name in {"TV", "Movies", "Movie", "hlink", "downloads", "download", "volume3", "volume4"}:
        return False
    return len(path.parts) >= 4


def _normalize_aliases(path_aliases: Dict[str, str]) -> Dict[str, str]:
    return {key.rstrip("/"): value.rstrip("/") for key, value in path_aliases.items() if key and value}


def _unique_paths(paths: Sequence[object]) -> List[str]:
    result: List[str] = []
    for path in paths:
        cleaned = str(path or "").rstrip("/")
        if cleaned and cleaned not in result:
            result.append(cleaned)
    return result


def _map_path(path: str, aliases: Dict[str, str]) -> str:
    normalized = str(path or "").rstrip("/")
    for source, target in sorted(aliases.items(), key=lambda item: len(item[0]), reverse=True):
        if normalized == source or normalized.startswith(source + "/"):
            return target + normalized[len(source) :]
    for source, target in sorted(aliases.items(), key=lambda item: len(item[1]), reverse=True):
        if normalized == target or normalized.startswith(target + "/"):
            return source + normalized[len(target) :]
    return normalized


def _path_variants(path: str, aliases: Dict[str, str]) -> Set[str]:
    normalized = str(path or "").rstrip("/")
    if not normalized:
        return set()
    variants = {normalized}
    for source, target in aliases.items():
        if normalized == source or normalized.startswith(source + "/"):
            variants.add(target + normalized[len(source) :])
        if normalized == target or normalized.startswith(target + "/"):
            variants.add(source + normalized[len(target) :])
    return {item.rstrip("/") for item in variants if item}


def _path_is_same_or_inside(candidate: str, root: str) -> bool:
    normalized_candidate = str(candidate or "").rstrip("/")
    normalized_root = str(root or "").rstrip("/")
    return bool(normalized_candidate and normalized_root and (normalized_candidate == normalized_root or normalized_candidate.startswith(normalized_root + "/")))
