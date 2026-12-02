import json
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from series_cloud_archiver.batch_runner import (
    AUTO_CLEANUP,
    AUTO_TRANSFER,
    BatchFinalizeActions,
    MANUAL_EXCLUSION,
    MANUAL_REVIEW,
    apply_finalize_expected_updates,
    build_batch_finalize_plan,
    build_batch_plan,
    build_batch_review_report,
    filter_batch_plan_by_review,
    merge_share_search_plans,
    normalize_manual_exclusions,
    render_batch_finalize_plan,
    render_batch_finalize_run,
    render_batch_plan,
    render_batch_review_report,
    render_batch_source_orphan_recovery,
    run_batch_finalize,
    run_batch_source_orphan_recovery,
)
from series_cloud_archiver.batch_preview import (
    build_batch_share_preview_plan,
    build_batch_share_receive_plan,
    render_batch_share_preview_report,
    render_batch_share_receive_plan,
)
from series_cloud_archiver.batch_transfer import (
    BatchTransferActions,
    render_batch_transfer_run,
    run_batch_transfer,
)
from series_cloud_archiver.cli import main


@dataclass
class FinalizeFakeConfig:
    mp_base_url: str = "http://mp.local"
    mp_token: str = "mp-token"
    qb_base_url: str = "http://qb.local"
    qb_user: str = "qb"
    qb_pass: str = "pass"
    mv3_base_url: str = "http://mv3.local"
    mv3_token: str = "mv3-token"
    emby_base_url: str = "http://emby.local"
    emby_key: str = "emby-key"
    emby_library_db_path: str = ""
    path_aliases: Optional[dict] = None


class FinalizeFakeActions:
    def __init__(self, fail_stage: str = "") -> None:
        self.fail_stage = fail_stage
        self.calls: list[tuple[str, dict]] = []
        self.cloud_duplicate_count = 0
        self.mp_scrape_timeout = False
        self.cleanup_already_absent = False
        self.cleanup_execute_source_left = False
        self.source_orphan_sources_already_missing = False

    def _ok(self, stage: str, **extra: object) -> dict:
        self.calls.append((stage, dict(extra)))
        ok = self.fail_stage != stage
        return {
            "mode": stage,
            "ok": ok,
            "ready_for_execute": ok,
            "blockers": [] if ok else [f"{stage}_failed"],
            "warnings": [],
            **extra,
        }

    def verify_strm(self, **kwargs: object) -> dict:
        return self._ok("strm-verify", expected=kwargs)

    def cloud_duplicate_cleanup(self, *args: object, **kwargs: object) -> dict:
        report = self._ok(
            "mv3-cloud-duplicate-video-cleanup-result",
            args=list(args),
            kwargs=kwargs,
            delete_plan={
                "duplicate_video_count": self.cloud_duplicate_count,
                "expected_delete_count": kwargs.get("expected_delete_count"),
            },
            summary={
                "video_file_count": 36 + self.cloud_duplicate_count,
                "episode_count": 36,
                "duplicate_episodes": list(range(1, self.cloud_duplicate_count + 1)),
            },
        )
        if kwargs.get("approve_delete"):
            self.cloud_duplicate_count = 0
        return report

    def audit_embedded_subtitles(self, **kwargs: object) -> dict:
        return self._ok(
            "strm-embedded-subtitle-audit",
            expected=kwargs,
            summary={
                "strm_file_count": 36,
                "files_with_chinese_embedded_subtitle_count": 36,
                "missing_chinese_embedded_subtitle_count": 0,
                "probe_failed_count": 0,
            },
        )

    def scrape_mp_strm(self, *args: object, **kwargs: object) -> dict:
        if self.mp_scrape_timeout:
            self.calls.append(("mp-scrape-strm-result", {"args": list(args), "kwargs": kwargs}))
            return {
                "mode": "mp-scrape-strm-result",
                "ok": False,
                "strm_path": kwargs.get("strm_path", ""),
                "mp_path": kwargs.get("mp_path", ""),
                "storage": kwargs.get("storage", ""),
                "item_type": kwargs.get("item_type", ""),
                "scrape": {
                    "http_status": 0,
                    "ok": False,
                    "request": {"path": kwargs.get("mp_path", ""), "storage": kwargs.get("storage", ""), "type": kwargs.get("item_type", "")},
                    "error_type": "TimeoutError",
                    "response": {"message": "timed out"},
                    "api_success": False,
                },
                "blockers": ["mp_scrape_request_failed"],
                "warnings": [],
            }
        return self._ok("mp-scrape-strm-result", args=list(args), kwargs=kwargs)

    def audit_nfo_language(self, **kwargs: object) -> dict:
        return self._ok("strm-nfo-language-audit", expected=kwargs)

    def emby_media_updated(self, *args: object, **kwargs: object) -> dict:
        return self._ok("emby-media-updated", args=list(args), kwargs=kwargs)

    def emby_delete_stale(self, *args: object, **kwargs: object) -> dict:
        return self._ok(
            "emby-delete-stale-paths",
            args=list(args),
            kwargs=kwargs,
            delete_results=[
                {
                    "id": f"emby-{len([call for call in self.calls if call[0] == 'emby-delete-stale-paths'])}",
                    "path": (kwargs.get("stale_path_prefixes") or [""])[0],
                    "ok": True,
                }
            ],
        )

    def cleanup_preview(self, **kwargs: object) -> dict:
        if self.cleanup_already_absent:
            self.calls.append(("cloud-hlink-cleanup-preview", {"expected": {"tmdbid": kwargs.get("expected_tmdbid")}, "hlink": {"path": kwargs.get("hlink_root")}}))
            return {
                "mode": "cloud-hlink-cleanup-preview",
                "ok": False,
                "ready_for_execute": False,
                "blockers": [
                    "hlink_episode_signal_missing",
                    "hlink_expected_episodes_missing",
                    "hlink_root_missing",
                    "qb_match_required",
                ],
                "warnings": [],
                "hlink": {"path": kwargs.get("hlink_root"), "exists": False, "video_count": 0},
                "filesystem": {"source_roots": [], "hlink_coverage": {"complete": False}},
            }
        return self._ok(
            "cloud-hlink-cleanup-preview",
            expected={
                "tmdbid": kwargs.get("expected_tmdbid"),
                "cloud_media_path": kwargs.get("cloud_media_path"),
            },
            hlink={"path": kwargs.get("hlink_root")},
            qbittorrent={"hashes": ["abcdef123456"], "matched_count": 1},
        )

    def qb_orphan_preview(self, **kwargs: object) -> dict:
        if self.cleanup_already_absent:
            hashes = kwargs.get("expected_hashes", [])
            source_roots = kwargs.get("source_roots", [])
            hlink_roots = kwargs.get("hlink_roots", [])
            self.calls.append(("qb-orphan-torrent-cleanup-preview", {"kwargs": kwargs}))
            return {
                "mode": "qb-orphan-torrent-cleanup-preview",
                "ok": False,
                "ready_for_execute": False,
                "expected": {
                    "qb_hashes": hashes,
                    "source_roots": source_roots,
                    "hlink_roots": hlink_roots,
                },
                "qbittorrent": {"missing_hashes": hashes, "matched_count": 0, "matches": []},
                "filesystem": {
                    "source_roots": [{"path": path, "exists": False, "video_count": 0} for path in source_roots],
                    "hlink_roots": [{"path": path, "exists": False, "video_count": 0} for path in hlink_roots],
                },
                "strm": {"ok": True},
                "cloud_media": {"ok": True},
                "blockers": ["qb_torrent_not_found"],
                "warnings": [],
            }
        return self._ok(
            "qb-orphan-torrent-cleanup-preview",
            expected={
                "qb_hashes": kwargs.get("expected_hashes"),
                "source_roots": kwargs.get("source_roots"),
                "hlink_roots": kwargs.get("hlink_roots"),
            },
            qbittorrent={"missing_hashes": kwargs.get("expected_hashes"), "matched_count": 0},
            filesystem={
                "source_roots": [{"path": path, "exists": False, "video_count": 0} for path in kwargs.get("source_roots", [])],
                "hlink_roots": [{"path": path, "exists": False, "video_count": 0} for path in kwargs.get("hlink_roots", [])],
            },
            strm={"ok": True},
            cloud_media={"ok": True},
        )

    def no_hash_local_absent_verify(self, **kwargs: object) -> dict:
        self.calls.append(("no-hash-local-absent-verify", {"kwargs": kwargs}))
        return {
            "mode": "no-hash-local-absent-verify",
            "title": kwargs.get("title", ""),
            "ok": True,
            "expected": {
                "tmdbid": kwargs.get("expected_tmdbid"),
                "season": kwargs.get("expected_season"),
                "source_roots": kwargs.get("source_roots"),
                "hlink_roots": kwargs.get("hlink_roots"),
                "strm_roots": kwargs.get("strm_roots"),
                "episode_count": kwargs.get("expected_episode_count"),
                "required_target_prefix": kwargs.get("required_target_prefix"),
            },
            "moviepilot": {"matched_count": 0},
            "qbittorrent": {"matched_count": 0, "matches": []},
            "filesystem": {
                "source_roots": [{"path": path, "exists": False, "video_count": 0} for path in kwargs.get("source_roots", [])],
                "hlink_roots": [{"path": path, "exists": False, "video_count": 0} for path in kwargs.get("hlink_roots", [])],
            },
            "strm": {"ok": True, "strm": {"combined": {"episode_count": kwargs.get("expected_episode_count"), "missing_in_range": []}}},
            "cloud_media": {"ok": True},
            "blockers": [],
            "warnings": [],
        }

    def cleanup_execute(self, *args: object, **kwargs: object) -> dict:
        if self.cleanup_execute_source_left:
            self.calls.append(("cloud-hlink-cleanup-execute", {"args": list(args), "kwargs": kwargs}))
            preview = args[0] if args and isinstance(args[0], dict) else {}
            expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
            hlink = preview.get("hlink") if isinstance(preview.get("hlink"), dict) else {}
            strm_root = "/example/host/strm/series/折腰 (2025) {tmdbid=296753}/Season 1"
            return {
                "mode": "cloud-hlink-cleanup-execute",
                "title": "折腰",
                "ok": False,
                "approved": True,
                "qb_delete": {"http_status": 200, "ok": True},
                "hlink_delete": {"path": hlink.get("path"), "ok": True},
                "verification": {
                    "ok": False,
                    "hlink_exists": False,
                    "qb_remaining": [],
                    "strm": {
                        "mode": "strm-verify",
                        "title": "折腰",
                        "ok": True,
                        "expected": {
                            "episode_count": expected.get("episode_count"),
                            "episode_min": expected.get("episode_min"),
                            "episode_max": expected.get("episode_max"),
                            "required_target_prefix": expected.get("required_target_prefix", ""),
                        },
                        "strm": {
                            "roots": [{"path": strm_root, "exists": True}],
                            "combined": {"episode_count": expected.get("episode_count"), "missing_in_range": []},
                        },
                        "blockers": [],
                    },
                    "source_roots": [
                        {"path": "/example/local-tv/source-a", "exists": True, "video_count": 35},
                        {"path": "/example/local-tv/source-b/episode36.mkv", "exists": True, "video_count": 1},
                    ],
                    "blockers": ["source_root_still_contains_video_files"],
                },
                "blockers": ["source_root_still_contains_video_files"],
                "warnings": [],
            }
        return self._ok("cloud-hlink-cleanup-execute", args=list(args), kwargs=kwargs)

    def empty_hlink_root_cleanup(self, **kwargs: object) -> dict:
        return self._ok("hlink-empty-root-cleanup", kwargs=kwargs)

    def source_orphan_multiroot_preview(self, **kwargs: object) -> dict:
        self.calls.append(("cloud-source-orphan-multiroot-cleanup-preview", {"kwargs": kwargs}))
        if self.source_orphan_sources_already_missing:
            return {
                "mode": "cloud-source-orphan-multiroot-cleanup-preview",
                "title": kwargs.get("title", ""),
                "ok": False,
                "ready_for_execute": False,
                "expected": {
                    "tmdbid": kwargs.get("expected_tmdbid"),
                    "episode_count": kwargs.get("expected_episode_count"),
                    "episode_min": kwargs.get("expected_episode_min"),
                    "episode_max": kwargs.get("expected_episode_max"),
                    "source_roots": kwargs.get("source_roots"),
                    "hlink_roots": kwargs.get("hlink_roots"),
                    "required_target_prefix": kwargs.get("required_target_prefix"),
                },
                "source_roots": [{"path": path, "exists": False, "video_count": 0} for path in kwargs.get("source_roots", [])],
                "hlink_roots": [{"path": path, "exists": False, "video_count": 0} for path in kwargs.get("hlink_roots", [])],
                "strm": {
                    "ok": True,
                    "strm": {
                        "roots": [{"path": kwargs.get("strm_root"), "exists": True}],
                        "combined": {"episode_count": kwargs.get("expected_episode_count"), "missing_in_range": []},
                    },
                },
                "cloud_media": {"ok": True},
                "qbittorrent": {"linked_count": 0, "hashes": []},
                "blockers": ["source_root_missing", "source_video_count_mismatch"],
                "warnings": [],
            }
        return {
            "mode": "cloud-source-orphan-multiroot-cleanup-preview",
            "title": kwargs.get("title", ""),
            "ok": self.fail_stage != "cloud-source-orphan-multiroot-cleanup-preview",
            "ready_for_execute": self.fail_stage != "cloud-source-orphan-multiroot-cleanup-preview",
            "expected": {
                "tmdbid": kwargs.get("expected_tmdbid"),
                "episode_count": kwargs.get("expected_episode_count"),
                "episode_min": kwargs.get("expected_episode_min"),
                "episode_max": kwargs.get("expected_episode_max"),
                "source_roots": kwargs.get("source_roots"),
                "hlink_roots": kwargs.get("hlink_roots"),
                "required_target_prefix": kwargs.get("required_target_prefix"),
            },
            "source_roots": [{"path": path, "exists": True, "video_count": 1} for path in kwargs.get("source_roots", [])],
            "hlink_roots": [{"path": path, "exists": False, "video_count": 0} for path in kwargs.get("hlink_roots", [])],
            "strm": {
                "ok": True,
                "strm": {
                    "roots": [{"path": kwargs.get("strm_root"), "exists": True}],
                    "combined": {"episode_count": kwargs.get("expected_episode_count"), "missing_in_range": []},
                },
            },
            "cloud_media": {"ok": True},
            "qbittorrent": {"linked_count": 0, "hashes": []},
            "blockers": [] if self.fail_stage != "cloud-source-orphan-multiroot-cleanup-preview" else ["source_orphan_preview_failed"],
            "warnings": [],
        }

    def source_orphan_multiroot_execute(self, *args: object, **kwargs: object) -> dict:
        self.calls.append(("cloud-source-orphan-multiroot-cleanup-execute", {"args": list(args), "kwargs": kwargs}))
        preview = args[0] if args and isinstance(args[0], dict) else {}
        expected = preview.get("expected") if isinstance(preview.get("expected"), dict) else {}
        strm = preview.get("strm") if isinstance(preview.get("strm"), dict) else {}
        strm_section = strm.get("strm") if isinstance(strm.get("strm"), dict) else {}
        roots = strm_section.get("roots") if isinstance(strm_section.get("roots"), list) else []
        return {
            "mode": "cloud-source-orphan-multiroot-cleanup-execute",
            "title": preview.get("title", ""),
            "ok": self.fail_stage != "cloud-source-orphan-multiroot-cleanup-execute",
            "approved": True,
            "current_precheck": preview,
            "source_delete": [{"path": path, "ok": True} for path in expected.get("source_roots", [])],
            "verification": {
                "ok": self.fail_stage != "cloud-source-orphan-multiroot-cleanup-execute",
                "strm": {
                    "mode": "strm-verify",
                    "title": preview.get("title", ""),
                    "ok": True,
                    "expected": {
                        "episode_count": expected.get("episode_count"),
                        "episode_min": expected.get("episode_min"),
                        "episode_max": expected.get("episode_max"),
                        "required_target_prefix": expected.get("required_target_prefix", ""),
                    },
                    "strm": {
                        "roots": roots,
                        "combined": {"episode_count": expected.get("episode_count"), "missing_in_range": []},
                    },
                    "blockers": [],
                },
                "source_roots": [{"path": path, "exists": False, "video_count": 0} for path in expected.get("source_roots", [])],
                "hlink_roots": [{"path": path, "exists": False, "video_count": 0} for path in expected.get("hlink_roots", [])],
                "blockers": [],
            },
            "blockers": [] if self.fail_stage != "cloud-source-orphan-multiroot-cleanup-execute" else ["source_orphan_execute_failed"],
            "warnings": [],
        }


class TransferFakeActions:
    def __init__(
        self,
        duplicate_after_organize: bool = False,
        staging_remains: bool = False,
        organized_title_with_year: bool = False,
        organize_fails_after_side_effect: bool = False,
        subtitle_lost_after_organize: bool = False,
        received_name: str = "折腰",
        direct_received_browse_missing: bool = False,
        receive_already_completed: bool = False,
        staging_preexists: bool = False,
        embedded_subtitle_ok: bool = True,
        embedded_subtitle_chinese_audio: bool = False,
    ) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.duplicate_after_organize = duplicate_after_organize
        self.staging_remains = staging_remains
        self.organized_title_with_year = organized_title_with_year
        self.organize_fails_after_side_effect = organize_fails_after_side_effect
        self.subtitle_lost_after_organize = subtitle_lost_after_organize
        self.received_name = received_name
        self.direct_received_browse_missing = direct_received_browse_missing
        self.receive_already_completed = receive_already_completed
        self.staging_preexists = staging_preexists
        self.embedded_subtitle_ok = embedded_subtitle_ok
        self.embedded_subtitle_chinese_audio = embedded_subtitle_chinese_audio
        self.organized = False
        self.received = False

    def receive_share(self, *args: object, **kwargs: object) -> dict:
        self.calls.append(("receive", {"args": list(args), "kwargs": kwargs}))
        self.received = True
        return {
            "mode": "mv3-share-receive-one-result",
            "ok": not self.receive_already_completed,
            "warnings": [],
            "target_path": kwargs.get("target_path"),
            "browse_selection": {"name": self.received_name},
            "video_file_count": 36,
            "episode_count": 36,
            "episode_min": 1,
            "episode_max": 36,
            "missing_expected": [],
            "receive": {
                "api_message": "转存失败: 文件已接收，无需重复接收！"
                if self.receive_already_completed
                else "转存成功"
            },
        }

    def ensure_path(self, *args: object, **kwargs: object) -> dict:
        self.calls.append(("ensure", {"args": list(args), "kwargs": kwargs}))
        return {
            "mode": "mv3-ensure-115-path-result",
            "ok": True,
            "target_path": args[2] if len(args) >= 3 else "",
            "steps": [
                {
                    "path": args[2] if len(args) >= 3 else "",
                    "action": "reused",
                }
            ],
        }

    def browse_cloud(self, *args: object, **kwargs: object) -> dict:
        self.calls.append(("browse", {"args": list(args), "kwargs": kwargs}))
        path = str(kwargs.get("path") or "")
        folder_id = str(kwargs.get("folder_id") or "")
        if path == "/未整理":
            return {
                "mode": "readonly-mv3-cloud-browse",
                "ok": True,
                "path": path,
                "summary": {
                    "video_file_count": 0,
                    "metadata_sidecar_file_count": 0,
                },
                "items": [
                    {
                        "kind": "folder",
                        "media_kind": "folder",
                        "name": self.received_name,
                        "file_id": "received-folder",
                    }
                ],
                "warnings": [],
            }
        if path == f"/未整理/{self.received_name}" and not self.received:
            if self.staging_preexists:
                return {
                    "mode": "readonly-mv3-cloud-browse",
                    "ok": True,
                    "path": path,
                    "folder_id": "preexisting-staging",
                    "summary": {
                        "video_file_count": 1,
                        "file_count": 1,
                        "folder_count": 0,
                        "metadata_sidecar_file_count": 0,
                    },
                    "items": [
                        {
                            "kind": "file",
                            "media_kind": "video",
                            "name": "旧残留 - S01E01.mkv",
                            "episode": 1,
                            "file_id": "staging-preexisting-file",
                        }
                    ],
                    "warnings": [],
                }
            return {
                "mode": "readonly-mv3-cloud-browse",
                "ok": False,
                "path": path,
                "summary": {
                    "video_file_count": 0,
                    "metadata_sidecar_file_count": 0,
                },
                "items": [],
                "warnings": ["path_info_not_found"],
            }
        if folder_id == "received-folder" and not self.organized:
            return self._received_browse_report(f"/未整理/{self.received_name}", folder_id)
        if folder_id == "received-folder" and self.organized and not self.staging_remains:
            return {
                "mode": "readonly-mv3-cloud-browse",
                "ok": True,
                "path": f"/未整理/{self.received_name}",
                "folder_id": folder_id,
                "summary": {
                    "video_file_count": 0,
                    "metadata_sidecar_file_count": 0,
                },
                "items": [],
                "warnings": [],
            }
        if folder_id == "received-folder" and self.organized and self.staging_remains:
            return {
                "mode": "readonly-mv3-cloud-browse",
                "ok": True,
                "path": f"/未整理/{self.received_name}",
                "folder_id": folder_id,
                "summary": {
                    "video_file_count": 1,
                    "metadata_sidecar_file_count": 0,
                },
                "items": [
                    {
                        "kind": "file",
                        "media_kind": "video",
                        "name": "折腰 - S01E33.mkv",
                        "episode": 33,
                        "file_id": "staging-leftover",
                    }
                ],
                "warnings": [],
            }
        if path == "/已整理/series":
            return {
                "mode": "readonly-mv3-cloud-browse",
                "ok": True,
                "path": path,
                "summary": {
                    "video_file_count": 0,
                    "metadata_sidecar_file_count": 0,
                },
                "items": [
                    {
                        "kind": "folder",
                        "media_kind": "unknown",
                        "name": "折腰 (2025) {tmdbid=296753}",
                        "file_id": "title-folder",
                    }
                ],
                "warnings": [],
            }
        if self.organized_title_with_year and path == "/已整理/series/折腰 {tmdbid=296753}/Season 1":
            return {
                "mode": "readonly-mv3-cloud-browse",
                "ok": False,
                "path": path,
                "summary": {
                    "video_file_count": 0,
                    "metadata_sidecar_file_count": 0,
                },
                "items": [],
                "warnings": ["path_info_not_found"],
            }
        if self.direct_received_browse_missing and path == f"/未整理/{self.received_name}":
            return {
                "mode": "readonly-mv3-cloud-browse",
                "ok": False,
                "path": path,
                "summary": {
                    "video_file_count": 0,
                    "metadata_sidecar_file_count": 0,
                },
                "items": [],
                "warnings": ["path_info_not_found"],
            }
        if path.startswith("/已整理/"):
            episodes = list(range(1, 37))
            if self.duplicate_after_organize:
                episodes = sorted(episodes + [33])
            subtitle_items = (
                []
                if self.subtitle_lost_after_organize
                else [
                    {
                        "kind": "file",
                        "media_kind": "subtitle_sidecar",
                        "name": f"折腰 - S01E{episode:02d}.zh.ass",
                        "episode": episode,
                        "file_id": f"organized-subtitle-{index}",
                    }
                    for index, episode in enumerate(range(1, 37), start=1)
                ]
            )
            return {
                "mode": "readonly-mv3-cloud-browse",
                "ok": True,
                "path": path,
                "summary": {
                    "video_file_count": len(episodes),
                    "subtitle_sidecar_file_count": len(subtitle_items),
                    "metadata_sidecar_file_count": 0,
                },
                "items": [
                    {
                        "kind": "file",
                        "media_kind": "video",
                        "name": f"折腰 - S01E{episode:02d}.mkv",
                        "episode": episode,
                        "file_id": f"organized-{index}",
                    }
                    for index, episode in enumerate(episodes, start=1)
                ] + subtitle_items,
                "warnings": [],
            }
        if path.startswith("/未整理/") and self.organized and not self.staging_remains:
            return {
                "mode": "readonly-mv3-cloud-browse",
                "ok": False,
                "path": path,
                "summary": {
                    "video_file_count": 0,
                    "metadata_sidecar_file_count": 0,
                },
                "items": [],
                "warnings": ["path_info_not_found"],
            }
        if path.startswith("/未整理/") and self.organized and self.staging_remains:
            return {
                "mode": "readonly-mv3-cloud-browse",
                "ok": True,
                "path": path,
                "summary": {
                    "video_file_count": 1,
                    "metadata_sidecar_file_count": 0,
                },
                "items": [
                    {
                        "kind": "file",
                        "media_kind": "video",
                        "name": "折腰 - S01E33.mkv",
                        "episode": 33,
                        "file_id": "staging-leftover",
                    }
                ],
                "warnings": [],
            }
        return {
            "mode": "readonly-mv3-cloud-browse",
            "ok": True,
            "path": path,
            "summary": {
                "video_file_count": 36,
                "metadata_sidecar_file_count": 0,
            },
            "items": [
                {
                    "kind": "file",
                    "media_kind": "video",
                    "name": f"折腰 - S01E{episode:02d}.mkv",
                    "file_id": f"file-{episode}",
                }
                for episode in range(1, 37)
            ],
            "warnings": [],
        }

    def _received_browse_report(self, path: str, folder_id: str = "") -> dict:
        return {
            "mode": "readonly-mv3-cloud-browse",
            "ok": True,
            "path": path,
            "folder_id": folder_id,
            "summary": {
                "video_file_count": 36,
                "metadata_sidecar_file_count": 0,
            },
            "items": [
                {
                    "kind": "file",
                    "media_kind": "video",
                    "name": f"折腰 - S01E{episode:02d}.mkv",
                    "episode": episode,
                    "file_id": f"file-{episode}",
                }
                for episode in range(1, 37)
            ],
            "warnings": [],
        }

    def audit_embedded_subtitles(self, *args: object, **kwargs: object) -> dict:
        self.calls.append(("embedded-subtitle", {"args": list(args), "kwargs": kwargs}))
        policy = str(kwargs.get("embedded_subtitle_policy") or "required")
        ok = self.embedded_subtitle_ok or (policy == "auto" and self.embedded_subtitle_chinese_audio)
        return {
            "mode": "mv3-cloud-embedded-subtitle-audit",
            "ok": ok,
            "path": kwargs.get("path", ""),
            "folder_id": kwargs.get("folder_id", ""),
            "expected": {
                "embedded_subtitle_policy": policy,
                "sidecar_subtitles_satisfy_requirement": False,
                "chinese_audio_satisfies_requirement_when_policy_auto": policy == "auto",
            },
            "summary": {
                "target_count": 36,
                "cloud_video_file_count": 36,
                "episode_count": 36,
                "files_with_chinese_embedded_subtitle_count": 36 if self.embedded_subtitle_ok else 0,
                "files_with_chinese_audio_count": 36 if self.embedded_subtitle_chinese_audio else 0,
                "files_with_chinese_audio_or_embedded_subtitle_count": 36 if ok else 0,
                "missing_chinese_embedded_subtitle_count": 0 if self.embedded_subtitle_ok else 36,
                "missing_required_chinese_subtitle_count": 0 if ok else 36,
                "probe_failed_count": 0,
            },
            "blockers": [] if ok else ["embedded_chinese_subtitle_missing"],
            "warnings": ["embedded_chinese_subtitle_missing_but_chinese_audio_present"] if ok and not self.embedded_subtitle_ok else [],
        }

    def organize_transfer(self, *args: object, **kwargs: object) -> dict:
        self.calls.append(("organize", {"args": list(args), "kwargs": kwargs}))
        self.organized = True
        if self.organize_fails_after_side_effect:
            return {
                "mode": "mv3-organize-transfer-result",
                "ok": False,
                "source_path": "/未整理/折腰",
                "target_dir": kwargs.get("target_dir"),
                "strm_dir": kwargs.get("strm_dir"),
                "blockers": ["mv3_transfer_request_failed"],
                "warnings": ["mv3_transfer_request_failed:timeout:timed out"],
            }
        return {
            "mode": "mv3-organize-transfer-result",
            "ok": True,
            "source_path": "/未整理/折腰",
            "target_dir": kwargs.get("target_dir"),
            "strm_dir": kwargs.get("strm_dir"),
            "source_subtitle_sidecar_count": 36 if self.subtitle_lost_after_organize else 0,
            "blockers": [],
            "warnings": [],
        }


def _batch_finalize_actions(actions: FinalizeFakeActions) -> BatchFinalizeActions:
    return BatchFinalizeActions(
        verify_strm=actions.verify_strm,
        cloud_duplicate_cleanup=actions.cloud_duplicate_cleanup,
        audit_embedded_subtitles=actions.audit_embedded_subtitles,
        scrape_mp_strm=actions.scrape_mp_strm,
        audit_nfo_language=actions.audit_nfo_language,
        emby_media_updated=actions.emby_media_updated,
        emby_delete_stale=actions.emby_delete_stale,
        cleanup_preview=actions.cleanup_preview,
        cleanup_execute=actions.cleanup_execute,
        empty_hlink_root_cleanup=actions.empty_hlink_root_cleanup,
        source_orphan_multiroot_preview=actions.source_orphan_multiroot_preview,
        source_orphan_multiroot_execute=actions.source_orphan_multiroot_execute,
        qb_orphan_preview=actions.qb_orphan_preview,
        no_hash_local_absent_verify=actions.no_hash_local_absent_verify,
    )


class BatchRunnerTest(unittest.TestCase):
    def _finalize_plan(self) -> dict:
        return {
            "mode": "readonly-batch-finalize-plan",
            "items": [
                {
                    "status": "planned_finalize",
                    "title": "折腰",
                    "tmdbid": 296753,
                    "season": 1,
                    "expected_episode_count": 36,
                    "expected_episodes": list(range(1, 37)),
                    "hlink_root": "/example/local-tv/折腰 (2025)/Season 1",
                    "strm_root": "/example/host/strm/series/折腰 (2025) {tmdbid=296753}/Season 1",
                    "mp_strm_root": "/example/mp/strm/series/折腰 (2025) {tmdbid=296753}/Season 1",
                    "service_strm_root": "/example/service/strm/series/折腰 (2025) {tmdbid=296753}/Season 1",
                    "cloud_title_path": "/已整理/series/折腰 (2025) {tmdbid=296753}",
                    "required_target_prefix": "/已整理/series/折腰 (2025) {tmdbid=296753}",
                    "forbidden_target_prefixes": ["/未整理", "/series/series"],
                    "command_context": {"report_prefix": "zheyao-296753-s01"},
                }
            ],
        }

    def _receive_plan(self, preview_report_path: str = "/tmp/preview.json", expected_staging_path: str = "/未整理/折腰") -> dict:
        return {
            "mode": "readonly-batch-mv3-share-receive-plan",
            "items": [
                {
                    "status": "approval_required",
                    "title": "折腰",
                    "tmdbid": 296753,
                    "season": 1,
                    "keyword": "折腰",
                    "selection_index": 2,
                    "channels": ["pansou"],
                    "browse_cid": "parent-cid",
                    "browse_index": 1,
                    "receive_mode": "receive_selected_folder",
                    "verified_folder_browse_report": preview_report_path,
                    "target_path": "/未整理",
                    "expected_staging_path": expected_staging_path,
                    "storage": "115-default",
                    "expected_episode_count": 36,
                    "expected_episode_min": 1,
                    "expected_episode_max": 36,
                    "expected_title_contains": "折腰",
                }
            ],
        }

    def test_batch_transfer_run_default_requires_receive_approval(self) -> None:
        actions = TransferFakeActions()
        with tempfile.TemporaryDirectory() as tmp:
            report = run_batch_transfer(
                self._receive_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                ),
            )

        self.assertEqual(report["planned_items"], 1)
        self.assertFalse(report["ok"])
        self.assertEqual(report["dry_run_items"], 1)
        self.assertEqual(actions.calls, [])
        self.assertEqual(report["items"][0]["status"], "approval_required")
        self.assertIn("receive_approval_required", report["items"][0]["blockers"])
        self.assertIn("Batch Transfer Run", render_batch_transfer_run(report, "markdown"))

    def test_batch_transfer_run_preflight_staging_browses_without_receive_approval(self) -> None:
        actions = TransferFakeActions()
        with tempfile.TemporaryDirectory() as tmp:
            report = run_batch_transfer(
                self._receive_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                preflight_staging=True,
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                ),
            )

        item = report["items"][0]
        self.assertFalse(report["ok"])
        self.assertEqual(report["dry_run_items"], 1)
        self.assertEqual(report["staging_preflight_items"], 1)
        self.assertEqual(item["status"], "approval_required")
        self.assertTrue(item["staging_preflight_ok"])
        self.assertIn("staging_preflight", item["stage_reports"])
        self.assertIn("receive_approval_required", item["blockers"])
        self.assertEqual([call[0] for call in actions.calls], ["browse"])

    def test_batch_transfer_run_receives_browses_and_organizes_after_approval(self) -> None:
        actions = TransferFakeActions()
        with tempfile.TemporaryDirectory() as tmp:
            strm_root = Path(tmp) / "strm"
            season_root = strm_root / "series" / "折腰 (2025) {tmdbid=296753}" / "Season 1"
            season_root.mkdir(parents=True)
            for episode in range(1, 37):
                (season_root / f"折腰 - S01E{episode:02d}.strm").write_text(
                    f"/已整理/series/折腰 (2025) {{tmdbid=296753}}/Season 1/折腰 - S01E{episode:02d}.mkv\n",
                    encoding="utf-8",
                )
            preview = Path(tmp) / "preview.json"
            preview.write_text(
                json.dumps({"ok": True, "episodes": list(range(1, 37)), "video_file_count": 36}),
                encoding="utf-8",
            )
            report = run_batch_transfer(
                self._receive_plan(str(preview)),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                approve_receive=True,
                approve_transfer=True,
                host_strm_root=str(strm_root),
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                    ensure_path=actions.ensure_path,
                ),
            )
            stage_files = [
                path
                for path in Path(tmp).glob("*.json")
                if path.name != "preview.json"
            ]

        self.assertTrue(report["ok"])
        self.assertEqual(report["received_items"], 1)
        self.assertEqual(report["organized_items"], 1)
        self.assertEqual([call[0] for call in actions.calls], ["browse", "ensure", "receive", "browse", "embedded-subtitle", "organize", "browse", "browse"])
        self.assertEqual(actions.calls[0][1]["kwargs"]["path"], "/未整理/折腰")
        self.assertEqual(actions.calls[1][1]["args"][2], "/未整理")
        self.assertEqual(actions.calls[2][1]["kwargs"]["target_path"], "/未整理")
        self.assertEqual(actions.calls[2][1]["kwargs"]["channels"], ["pansou"])
        self.assertEqual(actions.calls[3][1]["kwargs"]["path"], "/未整理/折腰")
        self.assertEqual(actions.calls[4][1]["kwargs"]["path"], "/未整理/折腰")
        self.assertEqual(actions.calls[4][1]["kwargs"]["expected_episode_count"], 36)
        self.assertEqual(actions.calls[5][1]["kwargs"]["target_dir"], "/已整理")
        self.assertEqual(actions.calls[5][1]["kwargs"]["strm_dir"], "/strm")
        self.assertEqual(actions.calls[6][1]["kwargs"]["path"], "/已整理/series/折腰 {tmdbid=296753}/Season 1")
        self.assertEqual(actions.calls[7][1]["kwargs"]["path"], "/未整理/折腰")
        self.assertEqual(report["items"][0]["status"], "organized_requires_finalize")
        self.assertIn("staging_preflight", report["items"][0]["stage_reports"])
        self.assertIn("staging_target_ensure", report["items"][0]["stage_reports"])
        self.assertIn("strm_output_verify", report["items"][0]["stage_reports"])
        self.assertEqual(len(stage_files), 9)

    def test_batch_transfer_run_blocks_when_source_subtitles_are_lost_after_organize(self) -> None:
        actions = TransferFakeActions(subtitle_lost_after_organize=True)
        with tempfile.TemporaryDirectory() as tmp:
            strm_root = Path(tmp) / "strm"
            season_root = strm_root / "series" / "折腰 (2025) {tmdbid=296753}" / "Season 1"
            season_root.mkdir(parents=True)
            for episode in range(1, 37):
                (season_root / f"折腰 - S01E{episode:02d}.strm").write_text(
                    f"/已整理/series/折腰 (2025) {{tmdbid=296753}}/Season 1/折腰 - S01E{episode:02d}.mkv\n",
                    encoding="utf-8",
                )
            preview = Path(tmp) / "preview.json"
            preview.write_text(
                json.dumps({"ok": True, "episodes": list(range(1, 37)), "video_file_count": 36}),
                encoding="utf-8",
            )
            report = run_batch_transfer(
                self._receive_plan(str(preview)),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                approve_receive=True,
                approve_transfer=True,
                host_strm_root=str(strm_root),
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                    ensure_path=actions.ensure_path,
                ),
            )

        item = report["items"][0]
        self.assertFalse(report["ok"])
        self.assertEqual(item["status"], "failed_post_organize_verify")
        self.assertIn("organized_subtitle_sidecars_missing", item["blockers"])

    def test_batch_transfer_run_blocks_before_organize_without_staging_embedded_chinese_subtitles(self) -> None:
        actions = TransferFakeActions(embedded_subtitle_ok=False)
        with tempfile.TemporaryDirectory() as tmp:
            preview = Path(tmp) / "preview.json"
            preview.write_text(
                json.dumps({"ok": True, "episodes": list(range(1, 37)), "video_file_count": 36}),
                encoding="utf-8",
            )
            report = run_batch_transfer(
                self._receive_plan(str(preview)),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                approve_receive=True,
                approve_transfer=True,
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                    ensure_path=actions.ensure_path,
                ),
            )

        item = report["items"][0]
        self.assertFalse(report["ok"])
        self.assertEqual(report["manual_review_items"], 1)
        self.assertEqual(item["status"], "manual_review_missing_embedded_chinese_subtitles")
        self.assertIn("embedded_chinese_subtitle_missing", item["blockers"])
        self.assertIn("staging_embedded_subtitle", item["stage_reports"])
        self.assertIn("staging_kept_unorganized_requires_manual_review", item["warnings"])
        self.assertNotIn("organize", [call[0] for call in actions.calls])

    def test_batch_transfer_run_auto_policy_allows_chinese_audio_without_embedded_subtitles(self) -> None:
        actions = TransferFakeActions(embedded_subtitle_ok=False, embedded_subtitle_chinese_audio=True)
        with tempfile.TemporaryDirectory() as tmp:
            preview = Path(tmp) / "preview.json"
            preview.write_text(
                json.dumps({"ok": True, "episodes": list(range(1, 37)), "video_file_count": 36}),
                encoding="utf-8",
            )
            strm_root = Path(tmp) / "strm"
            season_root = strm_root / "series" / "折腰 {tmdbid=296753}" / "Season 1"
            season_root.mkdir(parents=True)
            for episode in range(1, 37):
                (season_root / f"折腰 - S01E{episode:02d}.strm").write_text(
                    f"https://mv3.example/redirect?path=/已整理/series/折腰%20%7Btmdbid%3D296753%7D/Season%201/E{episode:02d}.mkv&pickcode=secret",
                    encoding="utf-8",
                )
            report = run_batch_transfer(
                self._receive_plan(str(preview)),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                approve_receive=True,
                approve_transfer=True,
                host_strm_root=str(strm_root),
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                    ensure_path=actions.ensure_path,
                ),
            )

        item = report["items"][0]
        self.assertEqual(item["status"], "organized_requires_finalize")
        self.assertTrue(item["embedded_subtitle_ok"])
        self.assertFalse(item["embedded_subtitles_required"])
        self.assertIn("organize", [call[0] for call in actions.calls])
        embedded_call = next(call for call in actions.calls if call[0] == "embedded-subtitle")
        self.assertEqual(embedded_call[1]["kwargs"]["embedded_subtitle_policy"], "auto")

    def test_batch_transfer_run_required_policy_blocks_chinese_audio_without_embedded_subtitles(self) -> None:
        actions = TransferFakeActions(embedded_subtitle_ok=False, embedded_subtitle_chinese_audio=True)
        with tempfile.TemporaryDirectory() as tmp:
            preview = Path(tmp) / "preview.json"
            preview.write_text(
                json.dumps({"ok": True, "episodes": list(range(1, 37)), "video_file_count": 36}),
                encoding="utf-8",
            )
            report = run_batch_transfer(
                self._receive_plan(str(preview)),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                approve_receive=True,
                approve_transfer=True,
                embedded_subtitle_policy="required",
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                    ensure_path=actions.ensure_path,
                ),
            )

        item = report["items"][0]
        self.assertEqual(item["status"], "manual_review_missing_embedded_chinese_subtitles")
        self.assertIn("embedded_chinese_subtitle_missing", item["blockers"])
        self.assertNotIn("organize", [call[0] for call in actions.calls])

    def test_batch_transfer_run_blocks_when_expected_staging_path_exists_before_receive(self) -> None:
        actions = TransferFakeActions(staging_preexists=True)
        with tempfile.TemporaryDirectory() as tmp:
            report = run_batch_transfer(
                self._receive_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                approve_receive=True,
                approve_transfer=True,
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                ),
            )

        item = report["items"][0]
        self.assertFalse(report["ok"])
        self.assertEqual(item["status"], "failed_staging_preflight")
        self.assertIn("staging_target_path_already_exists", item["blockers"])
        self.assertIn("staging_target_video_files_present", item["blockers"])
        self.assertIn("staging_preflight", item["stage_reports"])
        self.assertEqual([call[0] for call in actions.calls], ["browse"])

    def test_batch_transfer_run_blocks_when_staging_target_ensure_fails(self) -> None:
        actions = TransferFakeActions()

        def fail_ensure(*args: object, **kwargs: object) -> dict:
            actions.calls.append(("ensure", {"args": list(args), "kwargs": kwargs}))
            return {
                "mode": "mv3-ensure-115-path-result",
                "ok": False,
                "target_path": args[2] if len(args) >= 3 else "",
                "warnings": ["ensure_path_failed"],
            }

        with tempfile.TemporaryDirectory() as tmp:
            report = run_batch_transfer(
                self._receive_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                approve_receive=True,
                approve_transfer=True,
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                    ensure_path=fail_ensure,
                ),
            )

        item = report["items"][0]
        self.assertFalse(report["ok"])
        self.assertEqual(item["status"], "failed_staging_target_ensure")
        self.assertFalse(item["staging_target_ensure_ok"])
        self.assertIn("ensure_path_failed", item["blockers"])
        self.assertIn("staging_target_ensure", item["stage_reports"])
        self.assertEqual([call[0] for call in actions.calls], ["browse", "ensure"])

    def test_batch_transfer_run_resolves_received_folder_by_root_listing_when_path_has_slash(self) -> None:
        actions = TransferFakeActions(
            received_name="韩剧【夫妻的世界】(2020) 金喜爱 / 朴解浚",
            direct_received_browse_missing=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            preview = Path(tmp) / "preview.json"
            preview.write_text(
                json.dumps({"ok": True, "episodes": list(range(1, 37)), "video_file_count": 36}),
                encoding="utf-8",
            )
            report = run_batch_transfer(
                self._receive_plan(str(preview), expected_staging_path="/未整理/韩剧【夫妻的世界】(2020) 金喜爱 / 朴解浚"),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                approve_receive=True,
                approve_transfer=True,
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                ),
            )

        browse_calls = [call[1]["kwargs"] for call in actions.calls if call[0] == "browse"]
        item = report["items"][0]
        self.assertTrue(report["ok"])
        self.assertEqual(item["status"], "organized_requires_finalize")
        self.assertIn("received_path_resolve_01", item["stage_reports"])
        self.assertIn("received_path_resolve_02", item["stage_reports"])
        self.assertIn("staging_path_resolve_01", item["stage_reports"])
        self.assertEqual(browse_calls[0]["path"], "/未整理/韩剧【夫妻的世界】(2020) 金喜爱 / 朴解浚")
        self.assertEqual(browse_calls[1]["path"], "/未整理/韩剧【夫妻的世界】(2020) 金喜爱 / 朴解浚")
        self.assertEqual(browse_calls[2]["path"], "/未整理")
        self.assertEqual(browse_calls[3]["folder_id"], "received-folder")
        organize_call = next(call for call in actions.calls if call[0] == "organize")
        self.assertEqual(organize_call[1]["args"][2]["path"], "/未整理/韩剧【夫妻的世界】(2020) 金喜爱 / 朴解浚")

    def test_batch_transfer_run_reuses_staging_when_share_was_already_received(self) -> None:
        actions = TransferFakeActions(
            received_name="韩剧【夫妻的世界】(2020) 金喜爱 / 朴解浚",
            direct_received_browse_missing=True,
            receive_already_completed=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            preview = Path(tmp) / "preview.json"
            preview.write_text(
                json.dumps({"ok": True, "episodes": list(range(1, 37)), "video_file_count": 36}),
                encoding="utf-8",
            )
            report = run_batch_transfer(
                self._receive_plan(str(preview), expected_staging_path="/未整理/韩剧【夫妻的世界】(2020) 金喜爱 / 朴解浚"),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                approve_receive=True,
                approve_transfer=True,
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                ),
            )

        item = report["items"][0]
        self.assertTrue(report["ok"])
        self.assertEqual(report["received_items"], 1)
        self.assertTrue(item["receive_recovered_after_already_exists"])
        self.assertIn("receive_already_completed_reused_staging", item["warnings"])
        self.assertEqual(item["status"], "organized_requires_finalize")
        self.assertIn("organize", [call[0] for call in actions.calls])

    def test_batch_transfer_run_recovers_when_organize_times_out_but_post_verify_passes(self) -> None:
        actions = TransferFakeActions(organize_fails_after_side_effect=True)
        with tempfile.TemporaryDirectory() as tmp:
            preview = Path(tmp) / "preview.json"
            preview.write_text(
                json.dumps({"ok": True, "episodes": list(range(1, 37)), "video_file_count": 36}),
                encoding="utf-8",
            )
            report = run_batch_transfer(
                self._receive_plan(str(preview)),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                approve_receive=True,
                approve_transfer=True,
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                ),
            )

        item = report["items"][0]
        self.assertTrue(report["ok"])
        self.assertEqual(report["organized_items"], 1)
        self.assertEqual(item["status"], "organized_requires_finalize")
        self.assertFalse(item["organize_request_ok"])
        self.assertTrue(item["organize_ok"])
        self.assertTrue(item["organize_recovered_after_request_failure"])
        self.assertTrue(item["post_verify_ok"])
        self.assertIn("mv3_transfer_request_failed", item["warnings"])

    def test_batch_transfer_run_resolves_organized_folder_by_tmdbid_when_year_is_added(self) -> None:
        actions = TransferFakeActions(organized_title_with_year=True)
        with tempfile.TemporaryDirectory() as tmp:
            preview = Path(tmp) / "preview.json"
            preview.write_text(
                json.dumps({"ok": True, "episodes": list(range(1, 37)), "video_file_count": 36}),
                encoding="utf-8",
            )
            report = run_batch_transfer(
                self._receive_plan(str(preview)),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                approve_receive=True,
                approve_transfer=True,
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                ),
            )

        browse_paths = [call[1]["kwargs"]["path"] for call in actions.calls if call[0] == "browse"]
        self.assertTrue(report["ok"])
        self.assertEqual(report["items"][0]["organized_verify_path"], "/已整理/series/折腰 (2025) {tmdbid=296753}/Season 1")
        self.assertIn("/已整理/series", browse_paths)
        self.assertIn("/已整理/series/折腰 (2025) {tmdbid=296753}/Season 1", browse_paths)

    def test_batch_transfer_run_blocks_duplicate_organized_files_and_staging_leftovers(self) -> None:
        actions = TransferFakeActions(duplicate_after_organize=True, staging_remains=True)
        with tempfile.TemporaryDirectory() as tmp:
            preview = Path(tmp) / "preview.json"
            preview.write_text(
                json.dumps({"ok": True, "episodes": list(range(1, 37)), "video_file_count": 36}),
                encoding="utf-8",
            )
            report = run_batch_transfer(
                self._receive_plan(str(preview)),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                approve_receive=True,
                approve_transfer=True,
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                ),
            )

        item = report["items"][0]
        self.assertFalse(report["ok"])
        self.assertEqual(item["status"], "failed_post_organize_verify")
        self.assertIn("organized_duplicate_episodes_present", item["blockers"])
        self.assertIn("organized_video_file_count_mismatch", item["blockers"])
        self.assertIn("staging_video_files_remain", item["blockers"])

    def test_batch_transfer_run_blocks_strm_written_to_unrecognized_root(self) -> None:
        actions = TransferFakeActions()
        with tempfile.TemporaryDirectory() as tmp:
            strm_root = Path(tmp) / "strm"
            misplaced_root = strm_root / "未识别" / "折腰 (2025) {tmdbid=296753}" / "Season 1"
            misplaced_root.mkdir(parents=True)
            for episode in range(1, 37):
                (misplaced_root / f"折腰 - S01E{episode:02d}.strm").write_text(
                    f"/已整理/series/折腰 (2025) {{tmdbid=296753}}/Season 1/折腰 - S01E{episode:02d}.mkv\n",
                    encoding="utf-8",
                )
            preview = Path(tmp) / "preview.json"
            preview.write_text(
                json.dumps({"ok": True, "episodes": list(range(1, 37)), "video_file_count": 36}),
                encoding="utf-8",
            )
            report = run_batch_transfer(
                self._receive_plan(str(preview)),
                output_dir=tmp,
                config=FinalizeFakeConfig(),
                approve_receive=True,
                approve_transfer=True,
                host_strm_root=str(strm_root),
                actions=BatchTransferActions(
                    receive_share=actions.receive_share,
                    browse_cloud=actions.browse_cloud,
                    audit_embedded_subtitles=actions.audit_embedded_subtitles,
                    organize_transfer=actions.organize_transfer,
                ),
            )

        item = report["items"][0]
        self.assertFalse(report["ok"])
        self.assertEqual(item["status"], "failed_post_organize_verify")
        self.assertIn("strm_written_to_unrecognized_root", item["blockers"])
        self.assertIn("expected_strm_root_missing", item["blockers"])
        self.assertIn("strm_output_verify", item["stage_reports"])

    def test_batch_finalize_plan_builds_ordered_post_transfer_gates(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "settings": {
                "cloud_root": "/已整理/series",
                "host_strm_root": "/example/host/strm",
                "emby_strm_root": "/example/service/strm",
                "forbidden_target_prefixes": ["/未整理"],
            },
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "title": "折腰",
                    "tmdbid": 296753,
                    "season": 1,
                    "expected_episode_count": 36,
                    "source_paths": ["/example/local-tv/折腰 (2025)/Season 1"],
                    "source_qb_hashes": ["abcdef123456abcdef123456abcdef123456abcd"],
                    "cloud_media_path": "/已整理/series/折腰 (2025) {tmdbid=296753}/Season 1",
                    "strm_root": "/example/host/strm/series/折腰 (2025) {tmdbid=296753}/Season 1",
                }
            ],
        }

        report = build_batch_finalize_plan(batch_plan, env_file="/safe/.env")

        self.assertEqual(report["mode"], "readonly-batch-finalize-plan")
        self.assertEqual(report["finalize_ready_items"], 1)
        item = report["items"][0]
        self.assertEqual(item["status"], "planned_finalize")
        self.assertEqual(item["source_qb_hashes"], ["abcdef123456abcdef123456abcdef123456abcd"])
        self.assertEqual(item["service_strm_root"], "/example/service/strm/series/折腰 (2025) {tmdbid=296753}/Season 1")
        self.assertEqual(item["mp_strm_root"], "/example/service/strm/series/折腰 (2025) {tmdbid=296753}/Season 1")
        self.assertEqual(item["cloud_title_path"], "/已整理/series/折腰 (2025) {tmdbid=296753}")
        stages = [command["stage"] for command in item["commands"]]
        self.assertEqual(
            stages,
            [
                "strm_verify",
                "strm_embedded_subtitle_audit",
                "mp_scrape_strm",
                "strm_nfo_language_audit",
                "emby_media_updated_verify",
                "cloud_hlink_cleanup_preview",
                "cloud_hlink_cleanup_execute_approval_required",
            ],
        )
        commands = "\n".join(command["command"] for command in item["commands"])
        self.assertIn("--mp-path '/example/service/strm/series/折腰 (2025) {tmdbid=296753}/Season 1'", commands)
        self.assertIn("--cloud-media-path '/已整理/series/折腰 (2025) {tmdbid=296753}'", commands)
        self.assertIn("--embedded-subtitle-policy auto", commands)
        self.assertIn("# approval required before execution", commands)
        self.assertNotIn("--approve-delete", commands)
        self.assertIn("<full-qb-hash-from-cleanup-preview>", commands)
        rendered = render_batch_finalize_plan(report, "markdown")
        self.assertIn("Batch Finalize Plan", rendered)
        self.assertIn("折腰", rendered)

    def test_batch_finalize_plan_uses_offset_expected_episode_range(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "settings": {
                "cloud_root": "/已整理/series",
                "host_strm_root": "/example/host/strm",
                "emby_strm_root": "/example/service/strm",
            },
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "title": "Offset Show",
                    "tmdbid": 123,
                    "season": 2,
                    "expected_episode_count": 12,
                    "expected_episodes": list(range(13, 25)),
                    "source_paths": ["/example/local-tv/Offset Show/Season 2"],
                    "cloud_media_path": "/已整理/series/Offset Show {tmdbid=123}/Season 2",
                    "strm_root": "/example/host/strm/series/Offset Show {tmdbid=123}/Season 2",
                }
            ],
        }

        report = build_batch_finalize_plan(batch_plan, env_file="/safe/.env")
        commands = "\n".join(command["command"] for command in report["items"][0]["commands"])

        self.assertEqual(report["finalize_ready_items"], 1)
        self.assertIn("--expected-episode-count 12", commands)
        self.assertIn("--expected-episode-min 13", commands)
        self.assertIn("--expected-episode-max 24", commands)
        self.assertNotIn("--expected-episode-min 1 ", commands)

    def test_batch_finalize_plan_embedded_subtitle_policy_reaches_commands(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "settings": {
                "cloud_root": "/已整理/series",
                "host_strm_root": "/example/host/strm",
                "emby_strm_root": "/example/service/strm",
            },
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "title": "9号秘事",
                    "tmdbid": 61746,
                    "season": 8,
                    "expected_episode_count": 6,
                    "source_paths": ["/example/local-tv/9号秘事/Season 8"],
                    "cloud_media_path": "/已整理/series/9号秘事 (2014) {tmdbid=61746}/Season 8",
                    "strm_root": "/example/host/strm/series/9号秘事 (2014) {tmdbid=61746}/Season 8",
                }
            ],
        }

        report = build_batch_finalize_plan(
            batch_plan,
            env_file="/safe/.env",
            embedded_subtitle_policy="required",
        )
        item = report["items"][0]
        commands = "\n".join(command["command"] for command in item["commands"])

        self.assertEqual(report["settings"]["embedded_subtitle_policy"], "required")
        self.assertEqual(item["embedded_subtitle_policy"], "required")
        self.assertEqual(item["command_context"]["embedded_subtitle_policy"], "required")
        self.assertIn("--embedded-subtitle-policy required", commands)

    def test_batch_finalize_plan_blocks_stale_ready_rows_from_prior_review(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "settings": {
                "cloud_root": "/已整理/series",
                "host_strm_root": "/example/host/strm",
                "emby_strm_root": "/example/service/strm",
            },
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "title": "已清理剧",
                    "tmdbid": 4613,
                    "season": 1,
                    "expected_episode_count": 10,
                    "source_paths": ["/example/local-tv/已清理剧/Season 1"],
                    "cloud_media_path": "/已整理/series/已清理剧 (2001) {tmdbid=4613}/Season 1",
                    "strm_root": "/example/host/strm/series/已清理剧 (2001) {tmdbid=4613}/Season 1",
                }
            ],
        }
        review_report = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "done_cleanup_verified",
                    "title": "已清理剧",
                    "tmdbid": 4613,
                    "season": 1,
                }
            ],
        }

        report = build_batch_finalize_plan(batch_plan, env_file="/safe/.env", review_reports=[review_report])
        item = report["items"][0]

        self.assertEqual(report["finalize_ready_items"], 0)
        self.assertEqual(report["settings"]["review_report_count"], 1)
        self.assertEqual(item["status"], "skipped_finalize")
        self.assertEqual(item["review_decision"], "done_cleanup_verified")
        self.assertIn("review_decision_blocked:done_cleanup_verified", item["skip_reasons"])
        self.assertEqual(item["commands"], [])

    def test_batch_finalize_plan_can_separate_moviepilot_and_emby_paths(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "settings": {
                "cloud_root": "/已整理/series",
                "host_strm_root": "/example/host/strm",
                "emby_strm_root": "/example/emby/strm",
            },
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "title": "鱿鱼游戏",
                    "tmdbid": 93405,
                    "season": 1,
                    "expected_episode_count": 9,
                    "source_paths": ["/example/local-tv/鱿鱼游戏 (2021)/Season 1"],
                    "cloud_media_path": "/已整理/series/鱿鱼游戏 (2021) {tmdbid=93405}/Season 1",
                    "strm_root": "/example/host/strm/series/鱿鱼游戏 (2021) {tmdbid=93405}/Season 1",
                }
            ],
        }

        report = build_batch_finalize_plan(batch_plan, env_file="/safe/.env", mp_strm_root="/example/mp/strm")
        item = report["items"][0]
        commands = "\n".join(command["command"] for command in item["commands"])

        self.assertEqual(item["mp_strm_root"], "/example/mp/strm/series/鱿鱼游戏 (2021) {tmdbid=93405}/Season 1")
        self.assertEqual(item["service_strm_root"], "/example/emby/strm/series/鱿鱼游戏 (2021) {tmdbid=93405}/Season 1")
        self.assertIn("--mp-path '/example/mp/strm/series/鱿鱼游戏 (2021) {tmdbid=93405}/Season 1'", commands)
        self.assertIn("--updated-path '/example/emby/strm/series/鱿鱼游戏 (2021) {tmdbid=93405}'", commands)
        self.assertIn("--updated-path '/example/emby/strm/series/鱿鱼游戏 (2021) {tmdbid=93405}/Season 1'", commands)
        self.assertIn("--strm-path-prefix '/example/emby/strm/series/鱿鱼游戏 (2021) {tmdbid=93405}/Season 1'", commands)

    def test_batch_finalize_plan_prefers_strm_derived_cloud_prefix(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "settings": {
                "cloud_root": "/已整理/series",
                "host_strm_root": "/example/host/strm",
                "emby_strm_root": "/example/service/strm",
            },
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "title": "兄弟连",
                    "tmdbid": 4613,
                    "season": 1,
                    "expected_episode_count": 10,
                    "source_paths": ["/example/local-tv/兄弟连 (2001) {tmdbid=4613}/Season 01"],
                    "cloud_media_path": "/已整理/series/兄弟连 {tmdbid=4613}/Season 01",
                    "strm_root": "/example/host/strm/series/兄弟连 (2001) {tmdbid=4613}/Season 1",
                }
            ],
        }

        report = build_batch_finalize_plan(batch_plan, env_file="/safe/.env")
        item = report["items"][0]

        self.assertEqual(item["cloud_title_path"], "/已整理/series/兄弟连 (2001) {tmdbid=4613}")
        self.assertEqual(item["required_target_prefix"], "/已整理/series/兄弟连 (2001) {tmdbid=4613}/Season 1")

    def test_batch_finalize_plan_prefers_real_strm_target_prefix(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "settings": {
                "cloud_root": "/已整理/series",
                "host_strm_root": "/example/host/strm",
                "emby_strm_root": "/example/service/strm",
            },
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "title": "西部世界",
                    "tmdbid": 63247,
                    "season": 2,
                    "expected_episode_count": 10,
                    "source_paths": ["/example/local-tv/Westworld.S02"],
                    "cloud_media_path": "/organized-root/Westworld (2016)/Season 2",
                    "strm_target_prefix": "/organized-root/Westworld (2016)/Season 2",
                    "strm_root": "/example/host/strm/series/西部世界 (2016) {tmdbid=63247}/Season 02",
                }
            ],
        }

        report = build_batch_finalize_plan(batch_plan, env_file="/safe/.env")
        item = report["items"][0]

        self.assertEqual(item["cloud_title_path"], "/organized-root/Westworld (2016)")
        self.assertEqual(item["required_target_prefix"], "/organized-root/Westworld (2016)/Season 2")
        self.assertEqual(item["strm_target_prefix"], "/organized-root/Westworld (2016)/Season 2")

    def test_batch_finalize_plan_reads_real_target_prefix_from_strm_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            strm_root = tmp_path / "strm" / "series" / "西部世界 (2016) {tmdbid=63247}" / "Season 01"
            strm_root.mkdir(parents=True)
            for episode in [1, 2]:
                encoded = f"/已整理/series/西部世界%20(2016)/Season%201/Westworld.S01E{episode:02d}.mkv"
                (strm_root / f"Westworld.S01E{episode:02d}.strm").write_text(
                    f"https://mv3.example/redirect?path={encoded}&code=placeholder",
                    encoding="utf-8",
                )
            source_root = "/example-source/TV/Westworld.S01"
            hlink_root = "/example-hlink/TV/Westworld.S01"
            batch_plan = {
                "mode": "readonly-batch-state-plan",
                "items": [
                    {
                        "bucket": AUTO_CLEANUP,
                        "title": "西部世界",
                        "tmdbid": 63247,
                        "season": 1,
                        "expected_episode_count": 2,
                        "source_paths": [source_root],
                        "cloud_media_path": "/已整理/series/西部世界 {tmdbid=63247}/Season 01",
                        "strm_root": str(strm_root),
                    }
                ],
            }

            report = build_batch_finalize_plan(batch_plan, env_file="/safe/.env")

        item = report["items"][0]
        self.assertEqual(item["hlink_root"], hlink_root)
        self.assertEqual(item["required_target_prefix"], "/已整理/series/西部世界 (2016)/Season 1")
        self.assertEqual(item["strm_target_prefix"], "/已整理/series/西部世界 (2016)/Season 1")
        commands = "\n".join(command["command"] for command in item["commands"])
        self.assertIn(f"--hlink-root {hlink_root}", commands)
        self.assertIn("--required-target-prefix '/已整理/series/西部世界 (2016)/Season 1'", commands)

    def test_batch_plan_derives_missing_tmdbid_from_strm_root(self) -> None:
        cloud_report = {
            "mode": "readonly-cloud-check",
            "items": [
                {
                    "status": "cloud_strm_complete",
                    "title": "广告狂人 (2007) Season 07",
                    "tmdbid": 0,
                    "season": 7,
                    "expected_count": 14,
                    "strm_paths_sample": ["/strm/series/广告狂人 (2007) {tmdbid=1104}/Season 07/广告狂人 - S07E01.strm"],
                    "source_paths": ["/example/local-tv/广告狂人 (2007)/Season 07"],
                }
            ],
        }

        report = build_batch_plan(
            cloud_report=cloud_report,
            host_strm_root="/example/host/strm",
            cloud_root="/已整理/series",
        )
        item = report["items"][0]

        self.assertEqual(item["bucket"], AUTO_CLEANUP)
        self.assertEqual(item["tmdbid"], 1104)
        self.assertEqual(item["cloud_media_path"], "/已整理/series/广告狂人 (2007) Season 07 {tmdbid=1104}/Season 07")
        self.assertIn("--expected-tmdbid 1104", "\n".join(command["command"] for command in item["next_actions"]))

    def test_batch_plan_uses_real_strm_target_prefix_for_cloud_complete_item(self) -> None:
        cloud_report = {
            "mode": "readonly-cloud-check",
            "items": [
                {
                    "status": "cloud_strm_complete",
                    "title": "西部世界",
                    "tmdbid": 63247,
                    "season": 2,
                    "expected_count": 10,
                    "expected_episodes": list(range(1, 11)),
                    "strm_paths_sample": ["/strm/series/西部世界 (2016) {tmdbid=63247}/Season 02/Westworld S02E01.strm"],
                    "strm_target_prefix": "/organized-root/Westworld (2016)/Season 2",
                    "source_paths": ["/example/local-tv/Westworld.S02"],
                    "source_qb_hashes": ["5156eaba092143c5424c77af945a7ac4bd509074"],
                }
            ],
        }

        report = build_batch_plan(
            cloud_report=cloud_report,
            host_strm_root="/example/host/strm",
            cloud_root="/已整理/series",
        )
        item = report["items"][0]

        self.assertEqual(item["bucket"], AUTO_CLEANUP)
        self.assertEqual(item["cloud_media_path"], "/organized-root/Westworld (2016)/Season 2")
        self.assertEqual(item["strm_target_prefix"], "/organized-root/Westworld (2016)/Season 2")
        self.assertEqual(item["source_qb_hashes"], ["5156eaba092143c5424c77af945a7ac4bd509074"])
        command_text = "\n".join(command["command"] for command in item["next_actions"])
        self.assertIn('--required-target-prefix "/organized-root/Westworld (2016)/Season 2"', command_text)

    def test_batch_plan_sends_unrecognized_strm_complete_item_to_manual_review(self) -> None:
        cloud_report = {
            "mode": "readonly-cloud-check",
            "items": [
                {
                    "status": "cloud_strm_complete",
                    "title": "南部档案",
                    "tmdbid": 278605,
                    "season": 1,
                    "expected_count": 33,
                    "expected_episodes": list(range(1, 34)),
                    "strm_paths_sample": ["/strm/未识别/南部档案 (2026) {tmdbid=278605}/Season 1/南部档案 S01E01.strm"],
                    "strm_target_prefix": "/已整理/未识别/南部档案 (2026) {tmdbid=278605}/Season 1",
                    "source_paths": ["/example/local-tv/南部档案/Season 01"],
                    "source_qb_hashes": ["971e3adf18a67441ef25b6c929f774b7d54657e6"],
                }
            ],
        }

        report = build_batch_plan(
            cloud_report=cloud_report,
            host_strm_root="/example/host/strm",
            cloud_root="/已整理/series",
        )
        item = report["items"][0]

        self.assertEqual(item["bucket"], MANUAL_REVIEW)
        self.assertIn("strm_written_to_unrecognized_root", item["review_reasons"])
        self.assertIn("strm_written_to_unrecognized_root", item["blockers"])
        self.assertEqual(item["next_actions"], [])

    def test_batch_finalize_plan_skips_unrecognized_strm_rows_from_old_batch_plan(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "settings": {
                "cloud_root": "/已整理/series",
                "host_strm_root": "/example/host/strm",
                "emby_strm_root": "/example/service/strm",
            },
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "title": "南部档案",
                    "tmdbid": 278605,
                    "season": 1,
                    "expected_episode_count": 33,
                    "source_paths": ["/example/local-tv/南部档案/Season 01"],
                    "cloud_media_path": "/已整理/未识别/南部档案 (2026) {tmdbid=278605}/Season 1",
                    "strm_root": "/example/host/strm/未识别/南部档案 (2026) {tmdbid=278605}/Season 1",
                    "strm_target_prefix": "/已整理/未识别/南部档案 (2026) {tmdbid=278605}/Season 1",
                }
            ],
        }

        report = build_batch_finalize_plan(batch_plan)
        item = report["items"][0]

        self.assertEqual(report["finalize_ready_items"], 0)
        self.assertEqual(item["status"], "skipped_finalize")
        self.assertIn("strm_written_to_unrecognized_root", item["blockers"])
        self.assertEqual(item["commands"], [])

    def test_batch_finalize_plan_skips_manual_review_items(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "settings": {
                "cloud_root": "/已整理/series",
                "host_strm_root": "/example/host/strm",
                "emby_strm_root": "/example/service/strm",
            },
            "items": [
                {
                    "bucket": MANUAL_REVIEW,
                    "title": "折腰",
                    "tmdbid": 296753,
                    "season": 1,
                    "expected_episode_count": 36,
                    "source_paths": ["/example/local-tv/折腰 (2025)/Season 1"],
                    "cloud_media_path": "/已整理/series/折腰 (2025) {tmdbid=296753}/Season 1",
                    "strm_root": "/example/host/strm/series/折腰 (2025) {tmdbid=296753}/Season 1",
                }
            ],
        }

        report = build_batch_finalize_plan(batch_plan, env_file="/safe/.env")
        item = report["items"][0]

        self.assertEqual(report["finalize_ready_items"], 0)
        self.assertEqual(item["status"], "skipped_finalize")
        self.assertIn("not_ready_for_finalize:manual_review", item["skip_reasons"])
        self.assertEqual(item["commands"], [])

    def test_cli_writes_batch_finalize_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            batch = tmp_path / "batch.json"
            output = tmp_path / "finalize.json"
            batch.write_text(
                json.dumps(
                    {
                        "mode": "readonly-batch-state-plan",
                        "settings": {
                            "cloud_root": "/已整理/series",
                            "host_strm_root": "/example/host/strm",
                            "emby_strm_root": "/example/service/strm",
                        },
                        "items": [
                            {
                                "bucket": AUTO_CLEANUP,
                                "title": "折腰",
                                "tmdbid": 296753,
                                "season": 1,
                                "expected_episode_count": 36,
                                "source_paths": ["/example/local-tv/折腰 (2025)/Season 1"],
                                "cloud_media_path": "/已整理/series/折腰 (2025) {tmdbid=296753}/Season 1",
                                "strm_root": "/example/host/strm/series/折腰 (2025) {tmdbid=296753}/Season 1",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            exit_code = main(
                [
                    "batch-finalize-plan",
                    "--env-file",
                    "/safe/.env",
                    "--batch-plan",
                    str(batch),
                    "--format",
                    "json",
                    "--output",
                    str(output),
                ]
            )
            data = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(exit_code, 0)
        self.assertEqual(data["finalize_ready_items"], 1)
        self.assertIn("cloud_hlink_cleanup_preview", [item["stage"] for item in data["items"][0]["commands"]])

    def test_apply_expected_updates_builds_updated_finalize_plan(self) -> None:
        finalize_plan = self._finalize_plan()
        finalize_plan["settings"] = {"embedded_subtitle_policy": "required"}
        finalize_plan["items"][0]["embedded_subtitle_policy"] = "required"
        finalize_plan["items"][0]["command_context"]["embedded_subtitle_policy"] = "required"
        expected_update_plan = {
            "mode": "readonly-finalize-remediation-expected-update-plan",
            "items": [
                {
                    "status": "ready_for_expected_update",
                    "title": "折腰",
                    "tmdbid": 296753,
                    "season": 1,
                    "old_expected_episode_count": 36,
                    "new_expected_episode_count": 40,
                    "new_expected_episodes": list(range(1, 41)),
                },
                {
                    "status": "manual_review_required",
                    "title": "跳过",
                    "tmdbid": 1,
                    "season": 1,
                    "new_expected_episode_count": 10,
                    "new_expected_episodes": list(range(1, 11)),
                },
            ],
        }

        report = apply_finalize_expected_updates(finalize_plan, expected_update_plan)
        item = report["items"][0]
        command_text = "\n".join(str(command.get("command") or "") for command in item["commands"])

        self.assertEqual(report["planned_items"], 1)
        self.assertEqual(report["finalize_ready_items"], 1)
        self.assertEqual(report["settings"]["applied_expected_update_items"], 1)
        self.assertEqual(item["expected_episode_count"], 40)
        self.assertEqual(item["expected_episodes"], list(range(1, 41)))
        self.assertEqual(item["expected_episode_update"]["old_expected_episode_count"], 36)
        self.assertIn("--expected-episode-count 40", command_text)
        self.assertIn("--expected-nfo-count 40", command_text)
        self.assertIn("--embedded-subtitle-policy required", command_text)

    def test_apply_expected_updates_can_apply_cloud_season_and_service_roots(self) -> None:
        finalize_plan = self._finalize_plan()
        finalize_plan["settings"] = {"host_strm_root": "/example/host/strm"}
        finalize_plan["items"][0]["title"] = "主角"
        finalize_plan["items"][0]["tmdbid"] = 284110
        finalize_plan["items"][0]["expected_episode_count"] = 4
        finalize_plan["items"][0]["expected_episodes"] = list(range(1, 5))
        finalize_plan["items"][0]["strm_root"] = "/example/host/strm/series/主角 (2026) {tmdbid=284110}/Season 01"
        finalize_plan["items"][0]["mp_strm_root"] = "/example/mp/strm/series/主角 (2026) {tmdbid=284110}/Season 01"
        finalize_plan["items"][0]["service_strm_root"] = "/example/host/strm/series/主角 (2026) {tmdbid=284110}/Season 01"
        finalize_plan["items"][0]["cloud_media_path"] = "/已整理/series/主角 {tmdbid=284110}/Season 01"
        finalize_plan["items"][0]["cloud_title_path"] = "/已整理/series/主角 {tmdbid=284110}"
        finalize_plan["items"][0]["required_target_prefix"] = "/已整理/series/主角 (2026) {tmdbid=284110}/Season 01"
        expected_update_plan = {
            "mode": "readonly-finalize-remediation-expected-update-plan",
            "items": [
                {
                    "status": "ready_for_expected_update",
                    "title": "主角",
                    "tmdbid": 284110,
                    "season": 1,
                    "old_expected_episode_count": 4,
                    "new_expected_episode_count": 48,
                    "new_expected_episodes": list(range(1, 49)),
                    "cloud_season_path": "/已整理/series/主角 (2026) {tmdbid=284110}/Season 1",
                    "strm_root": "/example/host/strm/series/主角 (2026) {tmdbid=284110}/Season 01",
                }
            ],
        }

        report = apply_finalize_expected_updates(
            finalize_plan,
            expected_update_plan,
            mp_strm_root="/example/mp/strm",
            service_strm_root="/example/service/strm",
        )
        item = report["items"][0]
        command_text = "\n".join(str(command.get("command") or "") for command in item["commands"])

        self.assertEqual(item["expected_episode_count"], 48)
        self.assertEqual(item["cloud_media_path"], "/已整理/series/主角 (2026) {tmdbid=284110}/Season 1")
        self.assertEqual(item["cloud_title_path"], "/已整理/series/主角 (2026) {tmdbid=284110}")
        self.assertEqual(item["required_target_prefix"], "/已整理/series/主角 (2026) {tmdbid=284110}/Season 1")
        self.assertEqual(item["strm_target_prefix"], "/已整理/series/主角 (2026) {tmdbid=284110}/Season 1")
        self.assertEqual(item["mp_strm_root"], "/example/mp/strm/series/主角 (2026) {tmdbid=284110}/Season 01")
        self.assertEqual(item["service_strm_root"], "/example/service/strm/series/主角 (2026) {tmdbid=284110}/Season 01")
        self.assertIn("--required-target-prefix '/已整理/series/主角 (2026) {tmdbid=284110}/Season 1'", command_text)
        self.assertIn("--updated-path '/example/service/strm/series/主角 (2026) {tmdbid=284110}'", command_text)
        self.assertIn("--updated-path '/example/service/strm/series/主角 (2026) {tmdbid=284110}/Season 01'", command_text)
        self.assertNotIn("--updated-path '/example/host/strm", command_text)

    def test_cli_writes_finalize_plan_with_expected_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            finalize = tmp_path / "finalize.json"
            expected = tmp_path / "expected.json"
            output = tmp_path / "updated-finalize.json"
            finalize.write_text(json.dumps(self._finalize_plan(), ensure_ascii=False), encoding="utf-8")
            expected.write_text(
                json.dumps(
                    {
                        "mode": "readonly-finalize-remediation-expected-update-plan",
                        "items": [
                            {
                                "status": "ready_for_expected_update",
                                "title": "折腰",
                                "tmdbid": 296753,
                                "season": 1,
                                "new_expected_episode_count": 40,
                                "new_expected_episodes": list(range(1, 41)),
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            exit_code = main(
                [
                    "batch-finalize-apply-expected-updates",
                    "--finalize-plan",
                    str(finalize),
                    "--expected-update-plan",
                    str(expected),
                    "--format",
                    "json",
                    "--output",
                    str(output),
                ]
            )
            payload = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["planned_items"], 1)
        self.assertEqual(payload["items"][0]["expected_episode_count"], 40)

    def test_batch_finalize_plan_and_run_can_offset_ready_rows(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "title": "第一部",
                    "tmdbid": 1001,
                    "season": 1,
                    "expected_episode_count": 1,
                    "source_paths": ["/example/local-tv/第一部/Season 1"],
                    "strm_root": "/example/host/strm/series/第一部 {tmdbid=1001}/Season 1",
                    "cloud_media_path": "/已整理/series/第一部/Season 1",
                },
                {
                    "bucket": AUTO_CLEANUP,
                    "title": "第二部",
                    "tmdbid": 1002,
                    "season": 1,
                    "expected_episode_count": 1,
                    "source_paths": ["/example/local-tv/第二部/Season 1"],
                    "strm_root": "/example/host/strm/series/第二部 {tmdbid=1002}/Season 1",
                    "cloud_media_path": "/已整理/series/第二部/Season 1",
                },
                {
                    "bucket": AUTO_CLEANUP,
                    "title": "第三部",
                    "tmdbid": 1003,
                    "season": 1,
                    "expected_episode_count": 1,
                    "source_paths": ["/example/local-tv/第三部/Season 1"],
                    "strm_root": "/example/host/strm/series/第三部 {tmdbid=1003}/Season 1",
                    "cloud_media_path": "/已整理/series/第三部/Season 1",
                },
            ],
        }
        plan = build_batch_finalize_plan(
            batch_plan,
            host_strm_root="/example/host/strm",
            service_strm_root="/example/service/strm",
            offset=1,
            limit=1,
        )

        self.assertEqual(plan["settings"]["offset"], 1)
        self.assertEqual(plan["finalize_ready_items"], 1)
        self.assertEqual([item["title"] for item in plan["items"]], ["第二部"])

        with tempfile.TemporaryDirectory() as tmp:
            report = run_batch_finalize(
                build_batch_finalize_plan(
                    batch_plan,
                    host_strm_root="/example/host/strm",
                    service_strm_root="/example/service/strm",
                ),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                offset=2,
                limit=1,
                execute_scrape=True,
                actions=_batch_finalize_actions(FinalizeFakeActions()),
            )

        self.assertEqual(report["settings"]["offset"], 2)
        self.assertEqual(report["processed_items"], 1)
        self.assertEqual(report["items"][0]["title"], "第三部")

    def test_batch_finalize_plan_offset_limit_does_not_append_non_ready_rows(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "title": "第一部",
                    "tmdbid": 1001,
                    "season": 1,
                    "expected_episode_count": 1,
                    "source_paths": ["/example/local-tv/第一部/Season 1"],
                    "strm_root": "/example/host/strm/series/第一部 {tmdbid=1001}/Season 1",
                    "cloud_media_path": "/已整理/series/第一部/Season 1",
                },
                {
                    "bucket": AUTO_CLEANUP,
                    "title": "第二部",
                    "tmdbid": 1002,
                    "season": 1,
                    "expected_episode_count": 1,
                    "source_paths": ["/example/local-tv/第二部/Season 1"],
                    "strm_root": "/example/host/strm/series/第二部 {tmdbid=1002}/Season 1",
                    "cloud_media_path": "/已整理/series/第二部/Season 1",
                },
                {
                    "bucket": MANUAL_REVIEW,
                    "title": "待人工复核",
                    "tmdbid": 2001,
                    "season": 1,
                    "expected_episode_count": 1,
                    "source_paths": ["/example/local-tv/待人工复核/Season 1"],
                    "strm_root": "/example/host/strm/series/待人工复核 {tmdbid=2001}/Season 1",
                    "cloud_media_path": "/已整理/series/待人工复核/Season 1",
                },
            ],
        }

        report = build_batch_finalize_plan(
            batch_plan,
            host_strm_root="/example/host/strm",
            service_strm_root="/example/service/strm",
            offset=1,
            limit=10,
        )

        self.assertEqual(report["planned_items"], 1)
        self.assertEqual(report["finalize_ready_items"], 1)
        self.assertEqual([(item["title"], item["status"]) for item in report["items"]], [("第二部", "planned_finalize")])

    def test_batch_finalize_run_default_waits_for_delete_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )
            stage_files = sorted(Path(tmp).glob("*.json"))

        self.assertTrue(report["ok"])
        self.assertEqual(report["items"][0]["status"], "cleanup_waiting_for_approval")
        self.assertIn("strm-embedded-subtitle-audit", [call[0] for call in actions.calls])
        self.assertNotIn("cloud-hlink-cleanup-execute", [call[0] for call in actions.calls])
        self.assertEqual(len(stage_files), 7)
        rendered = render_batch_finalize_run(report, "markdown")
        self.assertIn("Batch Finalize Run", rendered)
        self.assertIn("cleanup_waiting_for_approval", rendered)

    def test_batch_finalize_run_embedded_subtitle_failure_stops_before_scrape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions(fail_stage="strm-embedded-subtitle-audit")
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=True,
                actions=_batch_finalize_actions(actions),
            )

        self.assertFalse(report["ok"])
        self.assertTrue(report["halted"])
        self.assertEqual(report["items"][0]["status"], "failed_embedded_subtitle")
        self.assertIn("strm-embedded-subtitle-audit_failed", report["items"][0]["blockers"])
        self.assertNotIn("mp-scrape-strm-result", [call[0] for call in actions.calls])
        self.assertNotIn("cloud-hlink-cleanup-execute", [call[0] for call in actions.calls])

    def test_batch_finalize_run_skips_manual_exclusion_without_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                manual_exclusions=[
                    {
                        "title": "折腰",
                        "tmdbid": 296753,
                        "season": 1,
                        "reason": "manual_exclusion:user_skip",
                    }
                ],
                actions=_batch_finalize_actions(actions),
            )

        self.assertTrue(report["ok"])
        self.assertEqual(report["status_counts"], {"skipped_manual_exclusion": 1})
        self.assertEqual(actions.calls, [])

    def test_batch_finalize_run_uses_moviepilot_path_separately_from_emby_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )

        self.assertTrue(report["ok"])
        scrape_call = next(call for call in actions.calls if call[0] == "mp-scrape-strm-result")
        emby_call = next(call for call in actions.calls if call[0] == "emby-media-updated")
        self.assertEqual(scrape_call[1]["kwargs"]["mp_path"], "/example/mp/strm/series/折腰 (2025) {tmdbid=296753}/Season 1")
        self.assertEqual(
            emby_call[1]["kwargs"]["updated_paths"],
            [
                "/example/service/strm/series/折腰 (2025) {tmdbid=296753}",
                "/example/service/strm/series/折腰 (2025) {tmdbid=296753}/Season 1",
            ],
        )
        self.assertEqual(emby_call[1]["kwargs"]["strm_path_prefixes"], ["/example/service/strm/series/折腰 (2025) {tmdbid=296753}/Season 1"])
        self.assertEqual(emby_call[1]["kwargs"]["verify_poll_seconds"], 3.0)
        self.assertEqual(emby_call[1]["kwargs"]["verify_max_wait_seconds"], 45)
        self.assertEqual(report["items"][0]["mp_strm_root"], "/example/mp/strm/series/折腰 (2025) {tmdbid=296753}/Season 1")
        self.assertEqual(report["items"][0]["service_strm_root"], "/example/service/strm/series/折腰 (2025) {tmdbid=296753}/Season 1")

    def test_batch_finalize_run_waits_for_cloud_duplicate_delete_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            actions.cloud_duplicate_count = 36
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )

        self.assertFalse(report["ok"])
        item = report["items"][0]
        self.assertEqual(item["status"], "cloud_duplicate_cleanup_waiting_for_approval")
        self.assertEqual(item["cloud_duplicate_video_count"], 36)
        self.assertIn("cloud_duplicate_delete_approval_required", item["blockers"])
        self.assertNotIn("mp-scrape-strm-result", [call[0] for call in actions.calls])

    def test_batch_finalize_run_previews_cleanup_before_emby_stale_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            actions.cloud_duplicate_count = 36
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}, emby_library_db_path="/emby/library.db"),
                execute_scrape=True,
                approve_cloud_duplicate_delete=True,
                approve_emby_stale_delete=True,
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )

        item = report["items"][0]
        self.assertTrue(report["ok"])
        self.assertEqual(item["status"], "cleanup_waiting_for_approval")
        self.assertEqual(item["cloud_duplicate_video_count_after_cleanup"], 0)
        call_names = [call[0] for call in actions.calls]
        self.assertGreaterEqual(call_names.count("mv3-cloud-duplicate-video-cleanup-result"), 3)
        self.assertEqual(call_names.count("emby-delete-stale-paths"), 1)
        self.assertNotIn("cloud-hlink-cleanup-execute", call_names)
        cleanup_preview_index = call_names.index("cloud-hlink-cleanup-preview")
        first_stale_delete_index = call_names.index("emby-delete-stale-paths")
        self.assertLess(cleanup_preview_index, first_stale_delete_index)
        stale_calls = [call for call in actions.calls if call[0] == "emby-delete-stale-paths"]
        self.assertEqual(stale_calls[0][1]["kwargs"]["delete_scope"], "season")
        self.assertEqual(stale_calls[0][1]["kwargs"]["stale_path_prefixes"], ["/example/local-tv/折腰 (2025)/Season 1"])
        emby_verify_after_delete = [call for call in actions.calls if call[0] == "emby-media-updated"][-1]
        self.assertEqual(emby_verify_after_delete[1]["kwargs"]["stale_path_prefixes"], ["/example/local-tv/折腰 (2025)/Season 1"])

    def test_batch_finalize_run_executes_cached_cleanup_preview_after_emby_stale_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}, emby_library_db_path="/emby/library.db"),
                execute_scrape=True,
                approve_emby_stale_delete=True,
                approve_delete=True,
                actions=_batch_finalize_actions(actions),
            )

        item = report["items"][0]
        self.assertTrue(report["ok"])
        self.assertEqual(item["status"], "cleanup_executed")
        call_names = [call[0] for call in actions.calls]
        self.assertEqual(call_names.count("cloud-hlink-cleanup-preview"), 1)
        self.assertIn("cloud-hlink-cleanup-execute", call_names)
        self.assertLess(call_names.index("cloud-hlink-cleanup-preview"), call_names.index("emby-delete-stale-paths"))
        self.assertLess(call_names.index("emby-delete-stale-paths"), call_names.index("cloud-hlink-cleanup-execute"))
        execute_call = next(call for call in actions.calls if call[0] == "cloud-hlink-cleanup-execute")
        self.assertEqual(execute_call[1]["args"][0]["mode"], "cloud-hlink-cleanup-preview")

    def test_batch_finalize_run_gate_failure_stops_item(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions(fail_stage="strm-nfo-language-audit")
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=True,
                actions=_batch_finalize_actions(actions),
            )

        self.assertFalse(report["ok"])
        self.assertTrue(report["halted"])
        self.assertEqual(report["items"][0]["status"], "failed_nfo_language")
        self.assertNotIn("emby-media-updated", [call[0] for call in actions.calls])
        self.assertNotIn("cloud-hlink-cleanup-execute", [call[0] for call in actions.calls])

    def test_batch_finalize_run_captures_item_exception_and_continues(self) -> None:
        plan = self._finalize_plan()
        second = json.loads(json.dumps(plan["items"][0]))
        second["season"] = 2
        second["command_context"] = {"report_prefix": "zheyao-296753-s02"}
        plan["items"].append(second)

        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            batch_actions = _batch_finalize_actions(actions)
            calls = {"count": 0}

            def flaky_cloud_duplicate(*args: object, **kwargs: object) -> dict:
                calls["count"] += 1
                if calls["count"] == 1:
                    raise TimeoutError("timed out")
                return actions.cloud_duplicate_cleanup(*args, **kwargs)

            batch_actions.cloud_duplicate_cleanup = flaky_cloud_duplicate
            report = run_batch_finalize(
                plan,
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=False,
                continue_on_error=True,
                actions=batch_actions,
            )
            exception_report = Path(tmp) / "zheyao-296753-s01-00-finalize-exception.json"
            self.assertFalse(report["ok"])
            self.assertFalse(report["halted"])
            self.assertEqual(report["processed_items"], 2)
            self.assertEqual(report["status_counts"]["failed_finalize_exception"], 1)
            self.assertEqual(report["status_counts"]["cleanup_waiting_for_approval"], 1)
            self.assertEqual(report["items"][0]["status"], "failed_finalize_exception")
            self.assertEqual(report["items"][0]["stages"][0]["stage"], "finalize_item_exception")
            self.assertIn("finalize_item_exception", report["items"][0]["blockers"])
            self.assertEqual(report["items"][1]["status"], "cleanup_waiting_for_approval")
            self.assertTrue(exception_report.exists())

    def test_batch_finalize_run_continues_after_moviepilot_scrape_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            actions.mp_scrape_timeout = True
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )

        item = report["items"][0]
        stage_map = {stage["stage"]: stage for stage in item["stages"]}
        self.assertTrue(report["ok"])
        self.assertFalse(report["halted"])
        self.assertEqual(item["status"], "cleanup_waiting_for_approval")
        self.assertFalse(stage_map["mp_scrape_strm"]["ok"])
        self.assertTrue(stage_map["strm_nfo_language_audit"]["ok"])
        self.assertTrue(stage_map["emby_media_updated_verify"]["ok"])
        self.assertIn("mp_scrape_timeout_continuing_to_nfo_audit", item["warnings"])
        self.assertNotIn("mp_scrape_request_failed", item["blockers"])
        call_names = [call[0] for call in actions.calls]
        self.assertIn("strm-nfo-language-audit", call_names)
        self.assertIn("emby-media-updated", call_names)
        self.assertIn("cloud-hlink-cleanup-preview", call_names)

    def test_batch_finalize_run_marks_already_absent_local_cleanup_as_noop(self) -> None:
        plan = self._finalize_plan()
        plan["items"][0]["source_paths"] = ["/example/source/TV/Westworld.S02"]
        plan["items"][0]["hlink_root"] = "/example/source/TV/Westworld.S02"
        plan["items"][0]["source_qb_hashes"] = ["5156eaba092143c5424c77af945a7ac4bd509074"]
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            actions.cleanup_already_absent = True
            report = run_batch_finalize(
                plan,
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={"/example/source": "/example/media"}),
                execute_scrape=True,
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )

        item = report["items"][0]
        self.assertTrue(report["ok"])
        self.assertEqual(item["status"], "already_cleaned_noop")
        self.assertEqual(item["blockers"], [])
        self.assertIn("local_cleanup_already_absent_noop", item["warnings"])
        call_names = [call[0] for call in actions.calls]
        self.assertIn("qb-orphan-torrent-cleanup-preview", call_names)
        self.assertNotIn("cloud-hlink-cleanup-execute", call_names)
        noop_call = next(call for call in actions.calls if call[0] == "qb-orphan-torrent-cleanup-preview")
        self.assertIn("/example/media/TV/Westworld.S02", noop_call[1]["kwargs"]["source_roots"])
        self.assertIn("/example/source/TV/Westworld.S02", noop_call[1]["kwargs"]["hlink_roots"])

    def test_batch_finalize_run_uses_no_hash_absent_gate_for_missing_local_roots(self) -> None:
        plan = self._finalize_plan()
        plan["items"][0]["source_paths"] = ["/example/source/TV/Missing.S01"]
        plan["items"][0]["hlink_root"] = "/example/source/TV/Missing.S01"
        plan["items"][0]["source_qb_hashes"] = []
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            actions.cleanup_already_absent = True
            report = run_batch_finalize(
                plan,
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={"/example/source": "/example/media"}),
                execute_scrape=True,
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )

        item = report["items"][0]
        self.assertTrue(report["ok"])
        self.assertEqual(item["status"], "already_cleaned_noop")
        self.assertIn("local_cleanup_already_absent_noop", item["warnings"])
        call_names = [call[0] for call in actions.calls]
        self.assertIn("no-hash-local-absent-verify", call_names)
        self.assertNotIn("qb-orphan-torrent-cleanup-preview", call_names)
        noop_call = next(call for call in actions.calls if call[0] == "no-hash-local-absent-verify")
        self.assertIn("/example/media/TV/Missing.S01", noop_call[1]["kwargs"]["source_roots"])
        self.assertIn("/example/source/TV/Missing.S01", noop_call[1]["kwargs"]["hlink_roots"])
        self.assertEqual(item["stages"][-1]["stage"], "no_hash_local_absent_noop_verify")

    def test_batch_finalize_run_moviepilot_timeout_still_stops_on_nfo_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions(fail_stage="strm-nfo-language-audit")
            actions.mp_scrape_timeout = True
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )

        item = report["items"][0]
        self.assertFalse(report["ok"])
        self.assertTrue(report["halted"])
        self.assertEqual(item["status"], "failed_nfo_language")
        self.assertIn("mp_scrape_timeout_continuing_to_nfo_audit", item["warnings"])
        self.assertIn("strm-nfo-language-audit_failed", item["blockers"])
        self.assertNotIn("emby-media-updated", [call[0] for call in actions.calls])
        self.assertNotIn("cloud-hlink-cleanup-preview", [call[0] for call in actions.calls])

    def test_batch_finalize_run_non_timeout_moviepilot_failure_stops_item(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions(fail_stage="mp-scrape-strm-result")
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )

        item = report["items"][0]
        self.assertFalse(report["ok"])
        self.assertTrue(report["halted"])
        self.assertEqual(item["status"], "failed_mp_scrape")
        self.assertIn("mp-scrape-strm-result_failed", item["blockers"])
        self.assertNotIn("strm-nfo-language-audit", [call[0] for call in actions.calls])
        self.assertNotIn("emby-media-updated", [call[0] for call in actions.calls])

    def test_batch_finalize_run_requires_delete_approval_to_execute_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=True,
                actions=_batch_finalize_actions(actions),
            )

        self.assertTrue(report["ok"])
        self.assertEqual(report["items"][0]["status"], "cleanup_executed")
        call_names = [call[0] for call in actions.calls]
        self.assertIn("cloud-hlink-cleanup-execute", call_names)
        self.assertIn("hlink-empty-root-cleanup", call_names)
        empty_root_call = next(call for call in actions.calls if call[0] == "hlink-empty-root-cleanup")
        self.assertEqual(empty_root_call[1]["kwargs"]["hlink_root"], "/example/local-tv/折腰 (2025)")
        self.assertTrue(empty_root_call[1]["kwargs"]["approve_delete"])

    def test_batch_finalize_run_waits_for_source_orphan_approval_after_partial_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            actions.cleanup_execute_source_left = True
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=True,
                actions=_batch_finalize_actions(actions),
            )

        item = report["items"][0]
        self.assertTrue(report["ok"])
        self.assertEqual(item["status"], "source_orphan_cleanup_waiting_for_approval")
        call_names = [call[0] for call in actions.calls]
        self.assertIn("cloud-hlink-cleanup-execute", call_names)
        self.assertIn("cloud-source-orphan-multiroot-cleanup-preview", call_names)
        self.assertNotIn("cloud-source-orphan-multiroot-cleanup-execute", call_names)
        self.assertNotIn("source_root_still_contains_video_files", item["blockers"])
        preview_call = next(call for call in actions.calls if call[0] == "cloud-source-orphan-multiroot-cleanup-preview")
        self.assertEqual(
            preview_call[1]["kwargs"]["source_roots"],
            ["/example/local-tv/source-a", "/example/local-tv/source-b/episode36.mkv"],
        )

    def test_batch_finalize_run_recovers_partial_cleanup_with_source_orphan_execute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            actions.cleanup_execute_source_left = True
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=True,
                approve_source_orphan_delete=True,
                approve_emby_stale_delete=True,
                actions=_batch_finalize_actions(actions),
            )

        item = report["items"][0]
        self.assertTrue(report["ok"])
        self.assertEqual(item["status"], "cleanup_executed")
        call_names = [call[0] for call in actions.calls]
        self.assertIn("cloud-source-orphan-multiroot-cleanup-preview", call_names)
        self.assertIn("cloud-source-orphan-multiroot-cleanup-execute", call_names)
        self.assertNotIn("source_root_still_contains_video_files", item["blockers"])

    def test_batch_source_orphan_recovery_run_uses_prior_failed_execute_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prior_stage = tmp_path / "old-execute.json"
            prior_stage.write_text(
                json.dumps(
                    {
                        "mode": "cloud-hlink-cleanup-execute",
                        "title": "折腰",
                        "ok": False,
                        "qb_delete": {"ok": True},
                        "hlink_delete": {"ok": True, "path": "/example/local-tv/折腰 (2025)/Season 1"},
                        "verification": {
                            "ok": False,
                            "hlink_exists": False,
                            "qb_remaining": [],
                            "strm": {
                                "mode": "strm-verify",
                                "ok": True,
                                "expected": {
                                    "episode_count": 36,
                                    "episode_min": 1,
                                    "episode_max": 36,
                                    "required_target_prefix": "/已整理/series/折腰 (2025) {tmdbid=296753}/Season 1",
                                },
                                "strm": {
                                    "roots": [
                                        {
                                            "path": "/example/host/strm/series/折腰 (2025) {tmdbid=296753}/Season 1",
                                            "exists": True,
                                        }
                                    ],
                                    "combined": {"episode_count": 36, "missing_in_range": []},
                                },
                            },
                            "source_roots": [
                                {"path": "/example/local-tv/source-a", "exists": True, "video_count": 35},
                                {"path": "/example/local-tv/source-b/episode36.mkv", "exists": True, "video_count": 1},
                            ],
                            "blockers": ["source_root_still_contains_video_files"],
                        },
                        "blockers": ["source_root_still_contains_video_files"],
                        "warnings": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            finalize = self._finalize_plan()
            finalize["items"][0]["status"] = "failed_cleanup_execute"
            finalize["items"][0]["stages"] = [
                {"stage": "strm_verify", "ok": True},
                {"stage": "strm_nfo_language_audit", "ok": True},
                {"stage": "emby_media_updated_verify", "ok": True},
                {
                    "stage": "cloud_hlink_cleanup_execute",
                    "ok": False,
                    "output": str(prior_stage),
                    "blockers": ["source_root_still_contains_video_files"],
                },
            ]
            actions = FinalizeFakeActions()
            report = run_batch_source_orphan_recovery(
                finalize,
                output_dir=str(tmp_path / "recovery-stages"),
                config=FinalizeFakeConfig(path_aliases={}),
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )

        self.assertTrue(report["ok"])
        self.assertEqual(report["status_counts"], {"source_orphan_cleanup_waiting_for_approval": 1})
        self.assertIn("Batch Source Orphan Recovery", render_batch_source_orphan_recovery(report, "markdown"))
        call_names = [call[0] for call in actions.calls]
        self.assertEqual(call_names, ["cloud-source-orphan-multiroot-cleanup-preview"])
        preview_call = actions.calls[0]
        self.assertEqual(
            preview_call[1]["kwargs"]["source_roots"],
            ["/example/local-tv/source-a", "/example/local-tv/source-b/episode36.mkv"],
        )

    def test_batch_source_orphan_recovery_marks_already_missing_sources_as_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prior_stage = tmp_path / "old-execute.json"
            prior_stage.write_text(
                json.dumps(
                    {
                        "mode": "cloud-hlink-cleanup-execute",
                        "title": "折腰",
                        "ok": False,
                        "qb_delete": {"ok": True},
                        "hlink_delete": {"ok": True, "path": "/example/local-tv/折腰 (2025)/Season 1"},
                        "verification": {
                            "ok": False,
                            "hlink_exists": False,
                            "qb_remaining": [],
                            "strm": {
                                "mode": "strm-verify",
                                "ok": True,
                                "expected": {
                                    "episode_count": 36,
                                    "episode_min": 1,
                                    "episode_max": 36,
                                    "required_target_prefix": "/已整理/series/折腰 (2025) {tmdbid=296753}/Season 1",
                                },
                                "strm": {
                                    "roots": [
                                        {
                                            "path": "/example/host/strm/series/折腰 (2025) {tmdbid=296753}/Season 1",
                                            "exists": True,
                                        }
                                    ],
                                    "combined": {"episode_count": 36, "missing_in_range": []},
                                },
                            },
                            "source_roots": [{"path": "/example/local-tv/source-a", "exists": True, "video_count": 36}],
                            "blockers": ["source_root_still_contains_video_files"],
                        },
                        "blockers": ["source_root_still_contains_video_files"],
                        "warnings": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            finalize = self._finalize_plan()
            finalize["items"][0]["status"] = "failed_cleanup_execute"
            finalize["items"][0]["stages"] = [
                {
                    "stage": "cloud_hlink_cleanup_execute",
                    "ok": False,
                    "output": str(prior_stage),
                    "blockers": ["source_root_still_contains_video_files"],
                },
            ]
            actions = FinalizeFakeActions()
            actions.source_orphan_sources_already_missing = True
            report = run_batch_source_orphan_recovery(
                finalize,
                output_dir=str(tmp_path / "recovery-stages"),
                config=FinalizeFakeConfig(path_aliases={}),
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )

        self.assertTrue(report["ok"])
        self.assertEqual(report["status_counts"], {"already_cleaned_noop": 1})
        item = report["items"][0]
        self.assertEqual(item["stages"][-1]["stage"], "no_hash_local_absent_noop_verify")
        self.assertIn("source_orphan_cleanup_already_absent_noop", item["warnings"])
        self.assertEqual(
            [call[0] for call in actions.calls],
            ["cloud-source-orphan-multiroot-cleanup-preview", "no-hash-local-absent-verify"],
        )

    def test_batch_review_report_combines_source_orphan_recovery_run(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "state": "planned_validation_then_cleanup",
                    "title": "折腰",
                    "tmdbid": 296753,
                    "season": 1,
                    "cloud_status": "cloud_strm_complete",
                    "expected_episode_count": 36,
                }
            ],
        }
        finalize_report = {
            "mode": "batch-finalize-run",
            "items": [
                {
                    "status": "failed_cleanup_execute",
                    "title": "折腰",
                    "tmdbid": 296753,
                    "season": 1,
                    "expected_episode_count": 36,
                    "blockers": ["source_root_still_contains_video_files"],
                    "stages": [
                        {"stage": "strm_verify", "ok": True},
                        {"stage": "strm_nfo_language_audit", "ok": True},
                        {"stage": "emby_media_updated_verify", "ok": True},
                        {"stage": "cloud_hlink_cleanup_execute", "ok": False, "blockers": ["source_root_still_contains_video_files"]},
                    ],
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            execute_path = tmp_path / "source-execute.json"
            execute_path.write_text(
                json.dumps(
                    {
                        "mode": "cloud-source-orphan-multiroot-cleanup-execute",
                        "title": "折腰",
                        "ok": True,
                        "current_precheck": {
                            "mode": "cloud-source-orphan-multiroot-cleanup-preview",
                            "title": "折腰",
                            "ok": True,
                            "expected": {
                                "tmdbid": 296753,
                                "episode_count": 36,
                                "episode_min": 1,
                                "episode_max": 36,
                                "source_roots": ["/example/source-a", "/example/source-b/episode36.mkv"],
                                "hlink_roots": ["/example/hlink/折腰 (2025)/Season 1"],
                                "required_target_prefix": "/已整理/series/折腰 (2025) {tmdbid=296753}/Season 1",
                            },
                            "qbittorrent": {"linked_count": 0},
                        },
                        "verification": {
                            "ok": True,
                            "source_roots": [
                                {"path": "/example/source-a", "exists": False},
                                {"path": "/example/source-b/episode36.mkv", "exists": False},
                            ],
                            "hlink_roots": [{"path": "/example/hlink/折腰 (2025)/Season 1", "exists": False}],
                            "strm": {
                                "mode": "strm-verify",
                                "title": "折腰",
                                "ok": True,
                                "expected": {"episode_count": 36},
                                "strm": {
                                    "roots": [
                                        {
                                            "path": "/example/strm/series/折腰 (2025) {tmdbid=296753}/Season 1",
                                            "exists": True,
                                        }
                                    ],
                                    "combined": {"episode_count": 36, "missing_in_range": []},
                                },
                                "blockers": [],
                            },
                            "blockers": [],
                        },
                        "blockers": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            recovery_report = {
                "mode": "batch-source-orphan-recovery-run",
                "items": [
                    {
                        "status": "cleanup_executed",
                        "title": "折腰",
                        "tmdbid": 296753,
                        "season": 1,
                        "stages": [
                            {
                                "stage": "source_orphan_multiroot_cleanup_execute",
                                "ok": True,
                                "output": str(execute_path),
                            }
                        ],
                    }
                ],
            }
            report = build_batch_review_report(
                batch_plan,
                finalize_run_reports=[finalize_report],
                post_cleanup_reports=[recovery_report],
            )

        self.assertEqual(report["decision_counts"]["done_cleanup_verified"], 1)
        item = report["items"][0]
        self.assertEqual(item["post_cleanup_status"], "cleanup_executed_verified")
        self.assertIn("batch-source-orphan-recovery-run", item["post_cleanup_reports"])
        self.assertIn("batch-finalize-run:strm_nfo_language_audit", item["post_cleanup_reports"])
        self.assertIn("batch-finalize-run:emby_media_updated_verify", item["post_cleanup_reports"])

    def test_batch_review_report_combines_source_orphan_recovery_noop_verify(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "state": "planned_validation_then_cleanup",
                    "title": "折腰",
                    "tmdbid": 296753,
                    "season": 1,
                    "cloud_status": "cloud_strm_complete",
                    "expected_episode_count": 36,
                }
            ],
        }
        finalize_report = {
            "mode": "batch-finalize-run",
            "items": [
                {
                    "status": "failed_cleanup_execute",
                    "title": "折腰",
                    "tmdbid": 296753,
                    "season": 1,
                    "expected_episode_count": 36,
                    "blockers": ["source_root_still_contains_video_files"],
                    "stages": [
                        {"stage": "strm_verify", "ok": True},
                        {"stage": "strm_nfo_language_audit", "ok": True},
                        {"stage": "emby_media_updated_verify", "ok": True},
                        {"stage": "cloud_hlink_cleanup_execute", "ok": False, "blockers": ["source_root_still_contains_video_files"]},
                    ],
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            noop_path = tmp_path / "noop.json"
            noop_path.write_text(
                json.dumps(
                    {
                        "mode": "no-hash-local-absent-verify",
                        "title": "折腰",
                        "ok": True,
                        "expected": {
                            "tmdbid": 296753,
                            "season": 1,
                            "episode_count": 36,
                            "required_target_prefix": "/已整理/series/折腰 (2025) {tmdbid=296753}/Season 1",
                        },
                        "moviepilot": {"matched_count": 0},
                        "qbittorrent": {"matched_count": 0},
                        "filesystem": {
                            "source_roots": [{"path": "/example/source-a", "exists": False}],
                            "hlink_roots": [{"path": "/example/hlink/折腰 (2025)/Season 1", "exists": False}],
                        },
                        "strm": {
                            "ok": True,
                            "strm": {
                                "roots": [{"path": "/example/strm/series/折腰 (2025) {tmdbid=296753}/Season 1"}],
                                "combined": {"episode_count": 36, "missing_in_range": []},
                            },
                        },
                        "cloud_media": {"ok": True},
                        "blockers": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            recovery_report = {
                "mode": "batch-source-orphan-recovery-run",
                "items": [
                    {
                        "status": "already_cleaned_noop",
                        "title": "折腰",
                        "tmdbid": 296753,
                        "season": 1,
                        "stages": [
                            {
                                "stage": "no_hash_local_absent_noop_verify",
                                "ok": True,
                                "output": str(noop_path),
                            }
                        ],
                    }
                ],
            }
            report = build_batch_review_report(
                batch_plan,
                finalize_run_reports=[finalize_report],
                post_cleanup_reports=[recovery_report],
            )

        self.assertEqual(report["decision_counts"]["done_cleanup_verified"], 1)
        item = report["items"][0]
        self.assertEqual(item["post_cleanup_status"], "cleanup_executed_verified")
        self.assertIn("batch-source-orphan-recovery-run", item["post_cleanup_reports"])
        self.assertIn("no-hash-local-absent-verify", item["post_cleanup_reports"])

    def test_batch_finalize_run_carries_cleanup_unlinked_video_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()

            def blocked_cleanup_preview(**kwargs: object) -> dict:
                return {
                    "mode": "cloud-hlink-cleanup-preview",
                    "ok": False,
                    "ready_for_execute": False,
                    "blockers": ["source_root_check_failed"],
                    "warnings": [],
                    "filesystem": {
                        "source_roots": [
                            {
                                "path": "/source/Band.of.Brothers",
                                "blocked": True,
                                "video_count": 12,
                                "linked_hlink_video_count": 10,
                                "unlinked_video_sample": [
                                    "/source/Band.of.Brothers.SP1.We.Stand.Alone.mkv",
                                    "/source/Band.of.Brothers.SP2.The.Making.mkv",
                                ],
                            }
                        ]
                    },
                }

            batch_actions = _batch_finalize_actions(actions)
            batch_actions.cleanup_preview = blocked_cleanup_preview
            report = run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=False,
                actions=batch_actions,
            )

        item = report["items"][0]
        self.assertEqual(item["status"], "failed_cleanup_preview")
        self.assertIn("source_root_check_failed", item["blockers"])
        self.assertIn("SP1.We.Stand.Alone", " ".join(item["cleanup_unlinked_video_sample"]))
        self.assertEqual(item["cleanup_blocked_source_roots"][0]["linked_hlink_video_count"], 10)
        self.assertEqual(item["cleanup_blocked_source_roots"][0]["video_count"], 12)

    def test_batch_finalize_run_uses_strm_paths_for_scrape_and_cloud_path_only_for_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            run_batch_finalize(
                self._finalize_plan(),
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )

        scrape_call = next(call for call in actions.calls if call[0] == "mp-scrape-strm-result")
        self.assertEqual(scrape_call[1]["kwargs"]["strm_path"], "/example/host/strm/series/折腰 (2025) {tmdbid=296753}/Season 1")
        self.assertEqual(scrape_call[1]["kwargs"]["mp_path"], "/example/mp/strm/series/折腰 (2025) {tmdbid=296753}/Season 1")
        self.assertNotIn("/已整理", scrape_call[1]["kwargs"]["strm_path"])
        nfo_call = next(call for call in actions.calls if call[0] == "strm-nfo-language-audit")
        self.assertEqual(nfo_call[1]["expected"]["expected_nfo_count"], 36)
        emby_call = next(call for call in actions.calls if call[0] == "emby-media-updated")
        self.assertEqual(
            emby_call[1]["kwargs"]["updated_paths"],
            [
                "/example/service/strm/series/折腰 (2025) {tmdbid=296753}",
                "/example/service/strm/series/折腰 (2025) {tmdbid=296753}/Season 1",
            ],
        )
        self.assertEqual(emby_call[1]["kwargs"]["strm_path_prefixes"], ["/example/service/strm/series/折腰 (2025) {tmdbid=296753}/Season 1"])
        self.assertEqual(emby_call[1]["kwargs"]["verify_poll_seconds"], 3.0)
        self.assertEqual(emby_call[1]["kwargs"]["verify_max_wait_seconds"], 45)
        cloud_duplicate_call = next(call for call in actions.calls if call[0] == "mv3-cloud-duplicate-video-cleanup-result")
        self.assertEqual(
            cloud_duplicate_call[1]["kwargs"]["season_path"],
            "/已整理/series/折腰 (2025) {tmdbid=296753}/Season 1",
        )
        cleanup_call = next(call for call in actions.calls if call[0] == "cloud-hlink-cleanup-preview")
        self.assertEqual(cleanup_call[1]["expected"]["cloud_media_path"], "/已整理/series/折腰 (2025) {tmdbid=296753}")

    def test_batch_finalize_run_prefers_strm_derived_prefix_when_target_prefix_missing(self) -> None:
        plan = self._finalize_plan()
        plan["items"][0]["title"] = "兄弟连"
        plan["items"][0]["tmdbid"] = 4613
        plan["items"][0]["expected_episode_count"] = 10
        plan["items"][0]["expected_episodes"] = list(range(1, 11))
        plan["items"][0]["strm_root"] = "/example/host/strm/series/兄弟连 (2001) {tmdbid=4613}/Season 1"
        plan["items"][0]["service_strm_root"] = "/example/service/strm/series/兄弟连 (2001) {tmdbid=4613}/Season 1"
        plan["items"][0]["cloud_title_path"] = "/已整理/series/兄弟连 {tmdbid=4613}"
        plan["items"][0]["required_target_prefix"] = "/已整理/series/兄弟连 {tmdbid=4613}/Season 01"
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            report = run_batch_finalize(
                plan,
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )

        verify_call = next(call for call in actions.calls if call[0] == "strm-verify")
        cleanup_call = next(call for call in actions.calls if call[0] == "cloud-hlink-cleanup-preview")
        self.assertEqual(report["items"][0]["status"], "cleanup_waiting_for_approval")
        self.assertEqual(verify_call[1]["expected"]["required_target_prefix"], "/已整理/series/兄弟连 (2001) {tmdbid=4613}/Season 1")
        self.assertEqual(cleanup_call[1]["expected"]["cloud_media_path"], "/已整理/series/兄弟连 (2001) {tmdbid=4613}")

    def test_batch_finalize_run_prefers_real_strm_target_prefix_over_derived_path(self) -> None:
        plan = self._finalize_plan()
        plan["items"][0]["title"] = "西部世界"
        plan["items"][0]["tmdbid"] = 63247
        plan["items"][0]["season"] = 2
        plan["items"][0]["expected_episode_count"] = 10
        plan["items"][0]["expected_episodes"] = list(range(1, 11))
        plan["items"][0]["strm_root"] = "/example/host/strm/series/西部世界 (2016) {tmdbid=63247}/Season 02"
        plan["items"][0]["service_strm_root"] = "/example/service/strm/series/西部世界 (2016) {tmdbid=63247}/Season 02"
        plan["items"][0]["cloud_title_path"] = "/organized-root/Westworld (2016)"
        plan["items"][0]["cloud_media_path"] = "/organized-root/Westworld (2016)/Season 2"
        plan["items"][0]["strm_target_prefix"] = "/organized-root/Westworld (2016)/Season 2"
        plan["items"][0]["required_target_prefix"] = "/organized-root/Westworld (2016)/Season 2"
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            report = run_batch_finalize(
                plan,
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )

        verify_call = next(call for call in actions.calls if call[0] == "strm-verify")
        cleanup_call = next(call for call in actions.calls if call[0] == "cloud-hlink-cleanup-preview")
        self.assertEqual(report["items"][0]["status"], "cleanup_waiting_for_approval")
        self.assertEqual(verify_call[1]["expected"]["required_target_prefix"], "/organized-root/Westworld (2016)/Season 2")
        self.assertEqual(cleanup_call[1]["expected"]["cloud_media_path"], "/organized-root/Westworld (2016)")

    def test_batch_finalize_run_maps_source_path_to_hlink_root(self) -> None:
        plan = self._finalize_plan()
        source_root = "/example-source/TV/天地剑心.S01"
        hlink_root = "/example-hlink/TV/天地剑心.S01"
        plan["items"][0]["source_paths"] = [source_root]
        plan["items"][0]["hlink_root"] = source_root
        with tempfile.TemporaryDirectory() as tmp:
            actions = FinalizeFakeActions()
            report = run_batch_finalize(
                plan,
                output_dir=tmp,
                config=FinalizeFakeConfig(path_aliases={}),
                execute_scrape=True,
                approve_delete=False,
                actions=_batch_finalize_actions(actions),
            )

        self.assertEqual(report["items"][0]["hlink_root"], hlink_root)
        cleanup_call = next(call for call in actions.calls if call[0] == "cloud-hlink-cleanup-preview")
        self.assertEqual(cleanup_call[1]["hlink"]["path"], hlink_root)

    def test_cli_writes_batch_finalize_run_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env_file = tmp_path / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "QB_BASE_URL=http://qb.local",
                        "MP_BASE_URL=http://mp.local",
                        "MP_API_TOKEN=token",
                        "EMBY_BASE_URL=http://emby.local",
                        "EMBY_API_KEY=emby",
                    ]
                ),
                encoding="utf-8",
            )
            plan = tmp_path / "finalize.json"
            output = tmp_path / "run.json"
            stages = tmp_path / "stages"
            bad_plan = self._finalize_plan()
            bad_plan["items"][0]["strm_root"] = str(tmp_path / "missing-strm")
            plan.write_text(json.dumps(bad_plan, ensure_ascii=False), encoding="utf-8")
            exit_code = main(
                [
                    "batch-finalize-run",
                    "--env-file",
                    str(env_file),
                    "--finalize-plan",
                    str(plan),
                    "--output-dir",
                    str(stages),
                    "--format",
                    "json",
                    "--output",
                    str(output),
                ]
            )
            data = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(exit_code, 1)
        self.assertEqual(data["items"][0]["status"], "failed_strm_verify")

    def test_complete_cloud_strm_item_gets_validation_cleanup_commands(self) -> None:
        plan = build_batch_plan(
            cloud_report={
                "mode": "readonly-cloud-check",
                "items": [
                    {
                        "status": "cloud_strm_complete",
                        "title": "演示剧 (2024) {tmdbid=123}",
                        "tmdbid": 123,
                        "season": 1,
                        "size_bytes": 100,
                        "expected_count": 2,
                        "strm_paths_sample": ["/example/host/strm/series/演示剧 (2024) {tmdbid=123}/Season 1/演示剧 - S01E01.strm"],
                        "source_paths": ["/example/local-tv/演示剧 (2024) {tmdbid=123}"],
                    }
                ],
            },
            host_strm_root="/example/host/strm",
            emby_strm_root="/example/service/strm",
            env_file="/safe/.env",
        )

        item = plan["items"][0]

        self.assertEqual(item["bucket"], AUTO_CLEANUP)
        self.assertEqual(item["cloud_media_path"], "/已整理/series/演示剧 (2024) {tmdbid=123}/Season 01")
        commands = "\n".join(action["command"] for action in item["next_actions"])
        self.assertIn("/example/host/strm/series/演示剧 (2024) {tmdbid=123}/Season 1", commands)
        self.assertIn("/example/service/strm/series/演示剧 (2024) {tmdbid=123}/Season 1", commands)
        self.assertNotIn("--approve-delete", commands)
        self.assertNotIn("--approve-mp-cleanup", commands)
        self.assertNotIn("/已整理/series/series", commands)

    def test_manual_exclusion_marks_cloud_complete_item_as_skipped(self) -> None:
        plan = build_batch_plan(
            cloud_report={
                "mode": "readonly-cloud-check",
                "items": [
                    {
                        "status": "cloud_strm_complete",
                        "title": "真相捕捉 (2019) {tmdbid=93166}",
                        "tmdbid": 93166,
                        "season": 3,
                        "size_bytes": 100,
                        "expected_count": 6,
                        "source_paths": ["/example/local-tv/真相捕捉/Season 03"],
                        "strm_paths_sample": [
                            "/example/strm/series/真相捕捉 (2019) {tmdbid=93166}/Season 03/真相捕捉 S03E01.strm"
                        ],
                    }
                ],
            },
            host_strm_root="/example/strm",
            emby_strm_root="/example/service/strm",
            manual_exclusions=[
                {
                    "title": "真相捕捉",
                    "tmdbid": 93166,
                    "season": 3,
                    "reason": "manual_exclusion:subtitle_not_available",
                }
            ],
        )

        self.assertEqual(plan["bucket_counts"], {MANUAL_EXCLUSION: 1})
        item = plan["items"][0]
        self.assertEqual(item["bucket"], MANUAL_EXCLUSION)
        self.assertEqual(item["state"], "skipped_by_manual_exclusion")
        self.assertIn("manual_exclusion", item["blockers"])
        self.assertIn("manual_exclusion:subtitle_not_available", item["review_reasons"])

    def test_not_found_with_good_share_candidate_gets_transfer_preview_bucket(self) -> None:
        plan = build_batch_plan(
            cloud_report={
                "mode": "readonly-cloud-check",
                "items": [
                    {
                        "status": "cloud_strm_not_found",
                        "title": "干净剧 (2025) {tmdbid=456}",
                        "tmdbid": 456,
                        "season": 1,
                        "size_bytes": 1000,
                        "expected_count": 10,
                        "source_paths": ["/example/local-tv/干净剧 (2025) {tmdbid=456}/Season 01"],
                    }
                ],
            },
            transfer_plan={
                "mode": "readonly-mv3-transfer-plan",
                "items": [
                    {
                        "title": "干净剧 (2025) {tmdbid=456}",
                        "tmdbid": 456,
                        "season": 1,
                        "size_bytes": 1000,
                        "expected_count": 10,
                        "source_paths": ["/example/local-tv/干净剧 (2025) {tmdbid=456}/Season 01"],
                    }
                ],
            },
            share_search_plan={
                "mode": "readonly-mv3-share-search-plan",
                "items": [
                    {
                        "title": "干净剧 (2025) {tmdbid=456}",
                        "tmdbid": 456,
                        "season": 1,
                        "recommended_candidate": {
                            "search_index": 2,
                            "search_keyword": "干净剧",
                            "score": 85,
                            "size_delta_ratio": 0.1,
                            "blockers": [],
                        },
                        "candidates": [{"score": 85}],
                    }
                ],
            },
            cloud_root="/已整理/series",
            mv3_strm_root="/strm",
            host_strm_root="/example/host/strm",
            env_file="/safe/.env",
        )

        item = plan["items"][0]

        self.assertEqual(item["bucket"], AUTO_TRANSFER)
        self.assertEqual(item["cloud_media_path"], "/已整理/series/干净剧 (2025) {tmdbid=456}/Season 01")
        commands = "\n".join(action["command"] for action in item["next_actions"])
        self.assertIn("--selection-index 2", commands)
        self.assertIn("/example/host/strm/series/干净剧 (2025) {tmdbid=456}/Season 01", commands)
        self.assertNotIn("--approve-receive", commands)
        self.assertNotIn("--approve-transfer", commands)

    def test_not_found_with_wrong_season_share_candidate_requires_review(self) -> None:
        plan = build_batch_plan(
            cloud_report={
                "items": [
                    {
                        "status": "cloud_strm_not_found",
                        "title": "怪奇物语",
                        "tmdbid": 66732,
                        "season": 4,
                        "size_bytes": 1000,
                        "expected_count": 9,
                        "source_paths": ["/example/local-tv/怪奇物语/Season 04"],
                    }
                ],
            },
            transfer_plan={
                "items": [
                    {
                        "title": "怪奇物语",
                        "tmdbid": 66732,
                        "season": 4,
                        "size_bytes": 1000,
                        "expected_count": 9,
                        "source_paths": ["/example/local-tv/怪奇物语/Season 04"],
                    }
                ],
            },
            share_search_plan={
                "items": [
                    {
                        "title": "怪奇物语",
                        "tmdbid": 66732,
                        "season": 4,
                        "recommended_candidate": {
                            "search_index": 15,
                            "title": "怪奇物语：1985故事集 S01E01-E10",
                            "score": 80,
                            "size_delta_ratio": 0.06,
                            "blockers": [],
                        },
                    }
                ],
            },
        )

        item = plan["items"][0]

        self.assertEqual(item["bucket"], MANUAL_REVIEW)
        self.assertIn("season_mismatch", item["review_reasons"])

    def test_not_found_with_spinoff_share_candidate_requires_review_even_when_season_matches(self) -> None:
        plan = build_batch_plan(
            cloud_report={
                "items": [
                    {
                        "status": "cloud_strm_not_found",
                        "title": "怪奇物语",
                        "tmdbid": 66732,
                        "season": 1,
                        "size_bytes": 43_000_000_000,
                        "expected_count": 8,
                        "source_paths": ["/example/local-tv/怪奇物语/Season 01"],
                    }
                ],
            },
            transfer_plan={
                "items": [
                    {
                        "title": "怪奇物语",
                        "tmdbid": 66732,
                        "season": 1,
                        "size_bytes": 43_000_000_000,
                        "expected_count": 8,
                        "source_paths": ["/example/local-tv/怪奇物语/Season 01"],
                    }
                ],
            },
            share_search_plan={
                "items": [
                    {
                        "title": "怪奇物语",
                        "tmdbid": 66732,
                        "season": 1,
                        "recommended_candidate": {
                            "search_index": 15,
                            "search_keyword": "怪奇物语",
                            "title": "📺 电视剧：怪奇物语：1985故事集 (2026) - S01E01-E10(完结)",
                            "score": 100,
                            "size_delta_ratio": 0.06,
                            "blockers": [],
                        },
                    }
                ],
            },
        )

        item = plan["items"][0]

        self.assertEqual(item["bucket"], MANUAL_REVIEW)
        self.assertIn("possible_chinese_subtitle_mismatch", item["review_reasons"])
        self.assertIn(
            "possible_chinese_subtitle_mismatch",
            item["candidate_diagnostics"]["best_candidate"]["blockers"],
        )

    def test_not_found_with_legacy_extra_episode_candidate_requires_review(self) -> None:
        plan = build_batch_plan(
            cloud_report={
                "items": [
                    {
                        "status": "cloud_strm_not_found",
                        "title": "怪奇物语",
                        "tmdbid": 66732,
                        "season": 1,
                        "size_bytes": 43_000_000_000,
                        "expected_count": 8,
                        "expected_episodes": list(range(1, 9)),
                        "source_paths": ["/example/local-tv/怪奇物语/Season 01"],
                    }
                ],
            },
            transfer_plan={
                "items": [
                    {
                        "title": "怪奇物语",
                        "tmdbid": 66732,
                        "season": 1,
                        "size_bytes": 43_000_000_000,
                        "expected_count": 8,
                        "expected_episodes": list(range(1, 9)),
                        "source_paths": ["/example/local-tv/怪奇物语/Season 01"],
                    }
                ],
            },
            share_search_plan={
                "items": [
                    {
                        "title": "怪奇物语",
                        "tmdbid": 66732,
                        "season": 1,
                        "recommended_candidate": {
                            "search_index": 3,
                            "search_keyword": "怪奇物语",
                            "title": "怪奇物语 S01E01-E10 完结",
                            "score": 95,
                            "size_delta_ratio": 0.06,
                            "blockers": [],
                            "episode_numbers": list(range(1, 11)),
                        },
                    }
                ],
            },
        )

        item = plan["items"][0]

        self.assertEqual(item["bucket"], MANUAL_REVIEW)
        self.assertIn("unexpected_episodes", item["review_reasons"])
        self.assertIn("unexpected_episodes", item["recommended_candidate"]["blockers"])
        self.assertIn("unexpected_episodes", item["candidate_diagnostics"]["best_candidate"]["blockers"])

    def test_complete_cloud_item_with_blocked_cleanup_preview_requires_review(self) -> None:
        plan = build_batch_plan(
            cloud_report={
                "items": [
                    {
                        "status": "cloud_strm_complete",
                        "title": "兄弟连",
                        "tmdbid": 4613,
                        "season": 1,
                        "size_bytes": 100,
                        "expected_count": 10,
                        "strm_paths_sample": ["/example/host/strm/series/兄弟连 (2001) {tmdbid=4613}/Season 01/兄弟连 - S01E01.strm"],
                        "source_paths": ["/example/local-tv/兄弟连 (2001) {tmdbid=4613}/Season 01"],
                    }
                ],
            },
            cleanup_preview_reports=[
                {
                    "mode": "readonly-mp-cleanup-preview",
                    "ok": False,
                    "ready_for_manual_cleanup_approval": False,
                    "expected_tmdbid": 4613,
                    "expected_season": 1,
                    "blockers": ["no_matching_mp_transfer_history"],
                }
            ],
        )

        item = plan["items"][0]

        self.assertEqual(item["bucket"], MANUAL_REVIEW)
        self.assertIn("cleanup_preview_not_ready", item["review_reasons"])
        self.assertIn("no_matching_mp_transfer_history", item["blockers"])
        self.assertEqual(item["cleanup_preview_ready"], False)

    def test_far_size_candidate_is_manual_review(self) -> None:
        plan = build_batch_plan(
            cloud_report={
                "items": [
                    {
                        "status": "cloud_strm_not_found",
                        "title": "大体积剧 (2023) {tmdbid=789}",
                        "tmdbid": 789,
                        "season": 1,
                        "size_bytes": 100,
                        "expected_count": 12,
                        "source_paths": ["/example/local-tv/大体积剧 (2023) {tmdbid=789}"],
                    }
                ]
            },
            transfer_plan={
                "items": [
                    {
                        "title": "大体积剧 (2023) {tmdbid=789}",
                        "tmdbid": 789,
                        "season": 1,
                        "size_bytes": 100,
                        "expected_count": 12,
                        "source_paths": ["/example/local-tv/大体积剧 (2023) {tmdbid=789}"],
                    }
                ]
            },
            share_search_plan={
                "items": [
                    {
                        "title": "大体积剧 (2023) {tmdbid=789}",
                        "tmdbid": 789,
                        "season": 1,
                        "recommended_candidate": {
                            "search_index": 1,
                            "score": 90,
                            "size_delta_ratio": 0.9,
                            "blockers": [],
                        },
                    }
                ]
            },
        )

        item = plan["items"][0]

        self.assertEqual(item["bucket"], MANUAL_REVIEW)
        self.assertIn("remote_size_not_similar_enough", item["review_reasons"])

    def test_merges_multiple_share_search_plans_and_keeps_best_duplicate(self) -> None:
        plan = build_batch_plan(
            cloud_report={
                "items": [
                    {
                        "status": "cloud_strm_not_found",
                        "title": "分段剧 (2024) {tmdbid=111}",
                        "tmdbid": 111,
                        "season": 1,
                        "size_bytes": 1000,
                        "expected_count": 8,
                        "source_paths": ["/example/local-tv/分段剧/Season 01"],
                    },
                    {
                        "status": "cloud_strm_not_found",
                        "title": "另一部 (2024) {tmdbid=222}",
                        "tmdbid": 222,
                        "season": 1,
                        "size_bytes": 2000,
                        "expected_count": 6,
                        "source_paths": ["/example/local-tv/另一部/Season 01"],
                    },
                ]
            },
            transfer_plan={
                "items": [
                    {
                        "title": "分段剧 (2024) {tmdbid=111}",
                        "tmdbid": 111,
                        "season": 1,
                        "size_bytes": 1000,
                        "expected_count": 8,
                        "source_paths": ["/example/local-tv/分段剧/Season 01"],
                    },
                    {
                        "title": "另一部 (2024) {tmdbid=222}",
                        "tmdbid": 222,
                        "season": 1,
                        "size_bytes": 2000,
                        "expected_count": 6,
                        "source_paths": ["/example/local-tv/另一部/Season 01"],
                    },
                ]
            },
            share_search_plans=[
                {
                    "mode": "readonly-mv3-share-search-plan",
                    "items": [
                        {
                            "title": "分段剧 (2024) {tmdbid=111}",
                            "tmdbid": 111,
                            "season": 1,
                            "priority": 1,
                            "recommended_candidate": {
                                "search_index": 1,
                                "search_keyword": "分段剧",
                                "score": 62,
                                "size_delta_ratio": 0.4,
                                "blockers": ["remote_size_not_similar_enough"],
                            },
                        }
                    ],
                },
                {
                    "mode": "readonly-mv3-share-search-plan",
                    "items": [
                        {
                            "title": "分段剧 (2024) {tmdbid=111}",
                            "tmdbid": 111,
                            "season": 1,
                            "priority": 1,
                            "recommended_candidate": {
                                "search_index": 3,
                                "search_keyword": "分段剧 完整",
                                "score": 88,
                                "size_delta_ratio": 0.08,
                                "blockers": [],
                            },
                        },
                        {
                            "title": "另一部 (2024) {tmdbid=222}",
                            "tmdbid": 222,
                            "season": 1,
                            "priority": 2,
                            "recommended_candidate": {
                                "search_index": 2,
                                "search_keyword": "另一部",
                                "score": 85,
                                "size_delta_ratio": 0.1,
                                "blockers": [],
                            },
                        },
                    ],
                },
            ],
        )

        self.assertEqual(plan["settings"]["share_search_plan_count"], 2)
        self.assertEqual(plan["bucket_counts"], {AUTO_TRANSFER: 2})
        first = next(item for item in plan["items"] if item["tmdbid"] == 111)
        self.assertEqual(first["recommended_candidate"]["search_index"], 3)
        self.assertEqual(first["recommended_candidate"]["search_keyword"], "分段剧 完整")
        self.assertEqual(first["merged_duplicate_count"], 2)

    def test_merge_share_search_plans_records_duplicates_on_item(self) -> None:
        merged = merge_share_search_plans(
            [
                {"items": [{"tmdbid": 1, "season": 1, "recommended_candidate": {"score": 10, "blockers": []}}]},
                {"items": [{"tmdbid": 1, "season": 1, "recommended_candidate": {"score": 20, "blockers": []}}]},
            ]
        )

        self.assertIsNotNone(merged)
        self.assertEqual(merged["input_plan_count"], 2)
        self.assertEqual(merged["items"][0]["recommended_candidate"]["score"], 20)
        self.assertEqual(merged["items"][0]["merged_duplicate_count"], 2)

    def test_renders_batch_plan_csv_for_manual_review(self) -> None:
        plan = build_batch_plan(
            cloud_report={
                "items": [
                    {
                        "status": "cloud_strm_not_found",
                        "title": "待复核",
                        "tmdbid": 123,
                        "season": 1,
                        "size_bytes": 100,
                        "expected_count": 2,
                    }
                ]
            }
        )

        rendered = render_batch_plan(plan, "csv")

        self.assertIn("bucket,state,title,tmdbid,season", rendered.splitlines()[0])
        self.assertIn("待复核", rendered)
        self.assertIn("missing_transfer_plan_row", rendered)
        self.assertIn("no_recommended_mv3_share_candidate", rendered)
        self.assertIn("missing_source_paths", rendered)

    def test_manual_review_includes_share_candidate_diagnostics(self) -> None:
        plan = build_batch_plan(
            cloud_report={
                "items": [
                    {
                        "status": "cloud_strm_not_found",
                        "title": "怪奇物语",
                        "tmdbid": 66732,
                        "season": 4,
                        "size_bytes": 1000,
                        "expected_count": 9,
                        "source_paths": ["/example/local-tv/怪奇物语/Season 04"],
                    }
                ]
            },
            transfer_plan={
                "items": [
                    {
                        "title": "怪奇物语",
                        "tmdbid": 66732,
                        "season": 4,
                        "size_bytes": 1000,
                        "expected_count": 9,
                        "source_paths": ["/example/local-tv/怪奇物语/Season 04"],
                    }
                ]
            },
            share_search_plan={
                "items": [
                    {
                        "title": "怪奇物语",
                        "tmdbid": 66732,
                        "season": 4,
                        "search_ok": True,
                        "search_result_count": 2,
                        "warnings": ["no_candidate_passed_recommendation_gate"],
                        "recommended_candidate": {},
                        "candidates": [
                            {
                                "search_index": 8,
                                "search_keyword": "怪奇物语 Season 04",
                                "title": "怪奇物语：1985故事集 S01E01-E10",
                                "score": 80,
                                "size_delta_ratio": 0.06,
                                "reasons": ["search_keyword_contains", "size_similar"],
                                "blockers": [],
                            },
                            {
                                "search_index": 9,
                                "search_keyword": "怪奇物语 Season 04",
                                "title": "Stranger Things Season 4 sample",
                                "score": 50,
                                "size_delta_ratio": 0.8,
                                "reasons": ["season_matches"],
                                "blockers": ["title_not_matched", "size_far_from_local"],
                            },
                        ],
                    }
                ]
            },
        )

        item = plan["items"][0]
        diagnostics = item["candidate_diagnostics"]

        self.assertEqual(item["bucket"], MANUAL_REVIEW)
        self.assertEqual(diagnostics["candidate_score_max"], 80)
        self.assertEqual(diagnostics["best_candidate"]["title"], "怪奇物语：1985故事集 S01E01-E10")
        self.assertIn("season_mismatch", diagnostics["best_candidate"]["blockers"])
        self.assertEqual(diagnostics["candidate_blocker_counts"]["season_mismatch"], 1)
        self.assertEqual(diagnostics["candidate_blocker_counts"]["title_not_matched"], 1)
        self.assertEqual(diagnostics["candidate_reason_counts"]["size_similar"], 1)

        rendered = render_batch_plan(plan, "csv")
        header = rendered.splitlines()[0]
        self.assertIn("best_candidate_title", header)
        self.assertIn("candidate_blocker_counts", header)
        self.assertIn("怪奇物语：1985故事集 S01E01-E10", rendered)
        self.assertIn("season_mismatch:1", rendered)
        self.assertIn("no_candidate_passed_recommendation_gate", rendered)

    def test_batch_review_report_combines_preview_and_finalize_results(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "state": "planned_validation_then_cleanup",
                    "title": "兄弟连",
                    "tmdbid": 4613,
                    "season": 1,
                    "cloud_status": "cloud_strm_complete",
                    "size": "45.5GB",
                    "size_bytes": 48_841_375_069,
                    "expected_episode_count": 10,
                    "expected_episodes": list(range(1, 11)),
                    "source_paths": ["/example/local-tv/兄弟连/Season 01"],
                    "strm_root": "/example/service/strm/series/兄弟连/Season 1",
                    "cloud_media_path": "/已整理/series/兄弟连/Season 1",
                },
                {
                    "bucket": MANUAL_REVIEW,
                    "state": "held_for_manual_review",
                    "title": "长安二十四计",
                    "tmdbid": 254482,
                    "season": 1,
                    "cloud_status": "cloud_strm_not_found",
                    "size": "193.4GB",
                    "size_bytes": 207_625_138_073,
                    "expected_episode_count": 28,
                    "expected_episodes": list(range(1, 29)),
                    "review_reasons": ["episode_coverage_unclear"],
                    "candidate_diagnostics": {
                        "search_result_count": 5,
                        "best_candidate": {
                            "title": "长安二十四计 S01E01-E14",
                            "score": 80,
                            "size_delta_ratio": 0.1,
                            "blockers": ["episode_coverage_unclear"],
                        },
                    },
                },
            ],
        }
        preview_report = {
            "mode": "readonly-batch-mv3-share-preview",
            "items": [
                {
                    "status": "preview_blocked",
                    "title": "长安二十四计",
                    "tmdbid": 254482,
                    "season": 1,
                    "preview_episode_count": 14,
                    "preview_missing_expected": list(range(15, 29)),
                    "preview_blockers": ["episode_count_mismatch"],
                    "candidate_score": 80,
                }
            ],
        }
        finalize_report = {
            "mode": "batch-finalize-run",
            "items": [
                {
                    "status": "failed_cleanup_preview",
                    "title": "兄弟连",
                    "tmdbid": 4613,
                    "season": 1,
                    "blockers": ["source_root_check_failed"],
                    "cleanup_unlinked_video_sample": [
                        "/source/Band.of.Brothers.SP1.We.Stand.Alone.mkv",
                        "/source/Band.of.Brothers.SP2.The.Making.mkv",
                    ],
                    "cleanup_blocked_source_roots": [
                        {
                            "path": "/source/Band.of.Brothers",
                            "video_count": 12,
                            "linked_hlink_video_count": 10,
                            "unlinked_video_sample": [
                                "/source/Band.of.Brothers.SP1.We.Stand.Alone.mkv",
                                "/source/Band.of.Brothers.SP2.The.Making.mkv",
                            ],
                        }
                    ],
                    "stages": [{"stage": "cloud_hlink_cleanup_preview", "ok": False}],
                }
            ],
        }

        report = build_batch_review_report(
            batch_plan,
            share_preview_reports=[preview_report],
            finalize_run_reports=[finalize_report],
        )

        self.assertEqual(report["decision_counts"]["blocked_after_finalize_gates"], 1)
        self.assertEqual(report["decision_counts"]["manual_review_preview_blocked"], 1)
        brother = next(item for item in report["items"] if item["tmdbid"] == 4613)
        changan = next(item for item in report["items"] if item["tmdbid"] == 254482)
        self.assertEqual(brother["decision"], "blocked_after_finalize_gates")
        self.assertIn("source_root_check_failed", brother["reason_summary"])
        self.assertEqual(brother["finalize_last_stage"], "cloud_hlink_cleanup_preview")
        self.assertIn("SP1.We.Stand.Alone", brother["finalize_cleanup_unlinked_videos"])
        self.assertIn("/source/Band.of.Brothers (10/12 linked)", brother["finalize_cleanup_blocked_source_roots"])
        self.assertEqual(changan["decision"], "manual_review_preview_blocked")
        self.assertIn("15-28", changan["preview_missing_expected"])
        rendered = render_batch_review_report(report, "csv")
        self.assertIn("decision,next_action,bucket,state,title", rendered.splitlines()[0])
        self.assertIn("blocked_after_finalize_gates", rendered)
        self.assertIn("manual_review_preview_blocked", rendered)
        self.assertIn("source_root_check_failed", rendered)
        self.assertIn("SP2.The.Making", rendered)

    def test_batch_review_report_marks_already_cleaned_noop_as_done(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "state": "planned_validation_then_cleanup",
                    "title": "西部世界",
                    "tmdbid": 63247,
                    "season": 2,
                    "cloud_status": "cloud_strm_complete",
                    "expected_episode_count": 10,
                    "expected_episodes": list(range(1, 11)),
                    "source_paths": ["/example/local-tv/Westworld.S02"],
                    "strm_root": "/example/service/strm/series/西部世界 (2016) {tmdbid=63247}/Season 02",
                    "cloud_media_path": "/已整理/series/西部世界 (2016)/Season 2",
                }
            ],
        }
        finalize_report = {
            "mode": "batch-finalize-run",
            "items": [
                {
                    "status": "already_cleaned_noop",
                    "title": "西部世界",
                    "tmdbid": 63247,
                    "season": 2,
                    "blockers": [],
                    "warnings": ["local_cleanup_already_absent_noop"],
                    "stages": [
                        {"stage": "strm_verify", "ok": True},
                        {"stage": "qb_orphan_noop_preview", "ok": True},
                    ],
                }
            ],
        }

        report = build_batch_review_report(batch_plan, finalize_run_reports=[finalize_report])

        self.assertEqual(report["decision_counts"]["done_already_cleaned_noop"], 1)
        item = report["items"][0]
        self.assertEqual(item["decision"], "done_already_cleaned_noop")
        self.assertEqual(item["finalize_status"], "already_cleaned_noop")
        self.assertEqual(item["finalize_last_stage"], "qb_orphan_noop_preview")
        self.assertIn("no-op", item["next_action"])
        rendered = render_batch_review_report(report, "csv")
        self.assertIn("done_already_cleaned_noop", rendered)

    def test_batch_review_report_marks_failed_transfer_for_manual_review(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_TRANSFER,
                    "state": "planned_share_preview",
                    "title": "亦舞之城",
                    "tmdbid": 263218,
                    "season": 1,
                    "cloud_status": "cloud_strm_not_found",
                    "expected_episode_count": 28,
                    "expected_episodes": list(range(1, 29)),
                }
            ],
        }
        transfer_report = {
            "mode": "batch-transfer-run",
            "items": [
                {
                    "status": "failed_receive",
                    "title": "亦舞之城",
                    "tmdbid": 263218,
                    "season": 1,
                    "blockers": ["receive_failed"],
                    "stage_reports": {"share_receive": "/reports/ywzc-share-receive.json"},
                }
            ],
        }
        preview_report = {
            "mode": "readonly-batch-mv3-share-preview",
            "items": [
                {
                    "status": "preview_ready_for_receive",
                    "title": "亦舞之城",
                    "tmdbid": 263218,
                    "season": 1,
                    "preview_episode_count": 28,
                }
            ],
        }

        report = build_batch_review_report(
            batch_plan,
            share_preview_reports=[preview_report],
            transfer_run_reports=[transfer_report],
        )

        self.assertEqual(report["input_report_counts"]["share_preview"], 1)
        self.assertEqual(report["input_report_counts"]["transfer_run"], 1)
        self.assertEqual(report["decision_counts"]["manual_review_transfer_failed"], 1)
        item = report["items"][0]
        self.assertEqual(item["decision"], "manual_review_transfer_failed")
        self.assertEqual(item["preview_status"], "preview_ready_for_receive")
        self.assertEqual(item["transfer_status"], "failed_receive")
        self.assertEqual(item["transfer_last_stage"], "share_receive")
        self.assertIn("receive_failed", item["reason_summary"])
        self.assertIn("不要清理本地", item["next_action"])
        rendered = render_batch_review_report(report, "csv")
        self.assertIn("manual_review_transfer_failed", rendered)
        self.assertIn("ywzc-share-receive", rendered)

    def test_batch_receive_plan_blocks_stale_ready_preview_from_failed_review(self) -> None:
        preview_report = {
            "mode": "readonly-batch-mv3-share-preview",
            "items": [
                {
                    "status": "preview_ready_for_receive",
                    "title": "爱情公寓",
                    "tmdbid": 68809,
                    "season": 1,
                    "keyword": "爱情公寓",
                    "selection_index": 1,
                    "expected_episode_count": 20,
                    "expected_episode_min": 1,
                    "expected_episode_max": 20,
                    "preview_report_path": "/reports/love-apartment-preview.json",
                    "preview_report": {
                        "ok": True,
                        "browse": {"path": "/share/爱情公寓/Season 1", "items": []},
                    },
                }
            ],
        }
        review_report = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "manual_review_transfer_failed",
                    "title": "爱情公寓",
                    "tmdbid": 68809,
                    "season": 1,
                }
            ],
        }

        report = build_batch_share_receive_plan(preview_report, env_file="/safe/.env", review_reports=[review_report])

        self.assertEqual(report["approval_required_items"], 0)
        self.assertEqual(report["skipped_items"], 1)
        item = report["items"][0]
        self.assertEqual(item["status"], "skipped_receive")
        self.assertEqual(item["review_decision"], "manual_review_transfer_failed")
        self.assertIn("review_decision_blocked:manual_review_transfer_failed", item["skip_reasons"])
        self.assertEqual(item["command"], "")

    def test_batch_receive_plan_allows_changed_candidate_ready_preview_after_prior_preview_block(self) -> None:
        preview_report = {
            "mode": "readonly-batch-mv3-share-preview",
            "items": [
                {
                    "status": "preview_ready_for_receive",
                    "title": "隐秘的角落",
                    "tmdbid": 104960,
                    "season": 1,
                    "keyword": "隐秘的角落",
                    "selection_index": 3,
                    "expected_episode_count": 12,
                    "expected_episode_min": 1,
                    "expected_episode_max": 12,
                    "expected_title_contains": "隐秘的角落",
                    "expected_resource_title": "隐秘的角落.全12集.2020.2160P",
                    "candidate_title": "隐秘的角落.全12集.2020.2160P",
                    "review_candidate_changed": True,
                    "preview_report_path": "/reports/hidden-corner-preview.json",
                    "preview_report": {
                        "ok": True,
                        "browse": {"path": "/share/隐秘的角落", "items": []},
                    },
                }
            ],
        }
        review_report = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "manual_review_preview_blocked",
                    "title": "隐秘的角落",
                    "tmdbid": 104960,
                    "season": 1,
                    "best_candidate_title": "隐秘的角落.全12集.2020.1080P",
                    "best_candidate_score": 65,
                    "best_candidate_size_delta_ratio": 0.5571,
                }
            ],
        }

        report = build_batch_share_receive_plan(preview_report, env_file="/safe/.env", review_reports=[review_report])

        self.assertEqual(report["approval_required_items"], 1)
        self.assertEqual(report["skipped_items"], 0)
        item = report["items"][0]
        self.assertEqual(item["status"], "approval_required")
        self.assertEqual(item["review_decision"], "manual_review_preview_blocked")
        self.assertNotIn("review_decision_blocked:manual_review_preview_blocked", item["skip_reasons"])
        self.assertEqual(item["approval_flag_required"], "--approve-receive")
        self.assertIn("approval required", item["command"])

    def test_batch_receive_plan_allows_changed_candidate_after_prior_receive_failure(self) -> None:
        preview_report = {
            "mode": "readonly-batch-mv3-share-preview",
            "items": [
                {
                    "status": "preview_ready_for_receive",
                    "title": "一饭封神",
                    "tmdbid": 296217,
                    "season": 1,
                    "keyword": "一饭封神",
                    "selection_index": 1,
                    "expected_episode_count": 25,
                    "expected_episode_min": 1,
                    "expected_episode_max": 25,
                    "expected_title_contains": "一饭封神",
                    "expected_resource_title": "一饭封神 更新至25集 4K",
                    "candidate_title": "一饭封神 更新至25集 4K",
                    "review_candidate_changed": True,
                    "preview_report_path": "/reports/yifengshen-preview.json",
                    "preview_report": {"ok": True, "selected": {"channel": "pansou"}, "browse": {"items": []}},
                }
            ],
        }
        failed_review = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "manual_review_transfer_failed",
                    "title": "一饭封神",
                    "tmdbid": 296217,
                    "season": 1,
                    "transfer_status": "failed_receive",
                    "transfer_last_stage": "share_receive",
                    "transfer_blockers": "receive_failed",
                    "best_candidate_title": "一饭封神 4K 53.92GB",
                    "best_candidate_score": 95,
                    "best_candidate_size_delta_ratio": 0.0287,
                }
            ],
        }

        report = build_batch_share_receive_plan(preview_report, env_file="/safe/.env", review_reports=[failed_review])
        item = report["items"][0]

        self.assertEqual(report["approval_required_items"], 1)
        self.assertEqual(item["status"], "approval_required")
        self.assertEqual(item["review_decision"], "manual_review_transfer_failed")
        self.assertNotIn("review_decision_blocked:manual_review_transfer_failed", item["skip_reasons"])
        self.assertIn("--channel pansou", item["command"])

    def test_batch_review_report_uses_post_cleanup_summary_as_verified_done(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "state": "planned_validation_then_cleanup",
                    "title": "爱情怎么翻译？ (2026) {tmdbid=229891} Season 01",
                    "tmdbid": 229891,
                    "season": 1,
                    "cloud_status": "cloud_strm_complete",
                    "expected_episode_count": 12,
                }
            ],
        }
        finalize_report = {
            "mode": "batch-finalize-run",
            "items": [
                {
                    "status": "cleanup_waiting_for_approval",
                    "title": "爱情怎么翻译？ (2026) {tmdbid=229891} Season 01",
                    "tmdbid": 229891,
                    "season": 1,
                    "stages": [{"stage": "cloud_hlink_cleanup_preview", "ok": True}],
                }
            ],
        }
        post_cleanup_report = {
            "mode": "cleanup-summary-20260630",
            "items": [
                {
                    "title": "爱情怎么翻译？ (2026) {tmdbid=229891} Season 01",
                    "status": "cleanup_executed_verified",
                    "result_zh": "已完成清理：qB 种子不存在；本地 hlink/source 均不存在；STRM 12/12 完整；NFO 中文审计通过；Emby 验证通过",
                    "qb_remaining": "0",
                    "hlink_exists": "false",
                    "source_exists": "false",
                    "strm_ok": "true",
                    "nfo_ok": "true",
                    "emby_ok": "true",
                    "reports": "cloud-hlink-cleanup-execute-love.json; post-cleanup-emby-love.json",
                }
            ],
        }

        report = build_batch_review_report(
            batch_plan,
            finalize_run_reports=[finalize_report],
            post_cleanup_reports=[post_cleanup_report],
        )

        self.assertEqual(report["input_report_counts"]["post_cleanup"], 1)
        self.assertEqual(report["decision_counts"]["done_cleanup_verified"], 1)
        item = report["items"][0]
        self.assertEqual(item["decision"], "done_cleanup_verified")
        self.assertEqual(item["finalize_status"], "cleanup_waiting_for_approval")
        self.assertEqual(item["post_cleanup_status"], "cleanup_executed_verified")
        self.assertIn("本地 hlink/source 均不存在", item["post_cleanup_result"])
        self.assertIn("post-cleanup-emby-love", item["post_cleanup_reports"])
        self.assertIn("已完成并复核清理", item["next_action"])
        rendered = render_batch_review_report(report, "csv")
        self.assertIn("done_cleanup_verified", rendered)
        self.assertIn("post_cleanup_status", rendered.splitlines()[0])

    def test_batch_review_report_combines_post_cleanup_gate_reports_as_verified_done(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "state": "planned_validation_then_cleanup",
                    "title": "夫妻的世界",
                    "tmdbid": 96164,
                    "season": 1,
                    "cloud_status": "cloud_strm_complete",
                    "expected_episode_count": 16,
                }
            ],
        }
        mp_verify = {
            "mode": "mp-cleanup-verify",
            "title": "夫妻的世界",
            "ok": True,
            "expected": {
                "tmdbid": 96164,
                "season": 1,
                "episode_count": 16,
                "episode_min": 1,
                "episode_max": 16,
            },
            "mp_transfer_history": {"records_matched": 0},
            "qbittorrent": {"matched_count": 0},
            "filesystem": {
                "source_roots": [{"path": "/example/source/fuqi", "exists": False}],
                "destination_roots": [{"path": "/example/hlink/TV/夫妻的世界 (2020) {tmdbid=96164}/Season 01", "exists": False}],
            },
            "strm": {
                "roots": [{"path": "/example/mv3/strm/series/夫妻的世界 (2020) {tmdbid=96164}/Season 1", "exists": True}],
                "combined": {"episode_count": 16, "episode_min": 1, "episode_max": 16, "missing_in_range": []},
            },
            "blockers": [],
        }
        nfo_audit = {
            "mode": "strm-nfo-language-audit",
            "ok": True,
            "expected": {"expected_nfo_count": 16},
            "summary": {"nfo_count": 17, "suspect_english_count": 0},
            "roots": [{"path": "/example/mv3/strm/series/夫妻的世界 (2020) {tmdbid=96164}/Season 1"}],
            "blockers": [],
        }
        emby_verify = {
            "mode": "emby-media-updated",
            "title": "夫妻的世界",
            "ok": True,
            "verification": {
                "strm_paths": [
                    {
                        "prefix": "/example/service/strm/series/夫妻的世界 (2020) {tmdbid=96164}/Season 1",
                        "episode_count": 16,
                    }
                ],
                "strm": {"episode_count": 16, "episode_min": 1, "episode_max": 16, "missing_in_range": []},
                "totals": {"stale_records": 0, "strm_records": 17},
                "blockers": [],
            },
            "blockers": [],
        }

        report = build_batch_review_report(
            batch_plan,
            post_cleanup_reports=[mp_verify, nfo_audit, emby_verify],
        )

        self.assertEqual(report["decision_counts"]["done_cleanup_verified"], 1)
        item = report["items"][0]
        self.assertEqual(item["decision"], "done_cleanup_verified")
        self.assertEqual(item["post_cleanup_status"], "cleanup_executed_verified")
        self.assertEqual(item["post_cleanup_result"], "已完成清理：qB 种子不存在；本地 hlink/source 均不存在；STRM 16/16 完整；NFO 中文审计通过；Emby 验证通过")
        self.assertIn("mp-cleanup-verify", item["post_cleanup_reports"])
        self.assertIn("strm-nfo-language-audit", item["post_cleanup_reports"])
        self.assertIn("emby-media-updated", item["post_cleanup_reports"])

    def test_batch_review_report_combines_finalize_gates_with_cloud_complete_cleanup_execute(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "state": "planned_validation_then_cleanup",
                    "title": "扫毒风暴",
                    "tmdbid": 292575,
                    "season": 1,
                    "cloud_status": "cloud_strm_complete",
                    "expected_episode_count": 33,
                }
            ],
        }
        finalize_report = {
            "mode": "batch-finalize-run",
            "items": [
                {
                    "status": "failed_cleanup_preview",
                    "title": "扫毒风暴",
                    "tmdbid": 292575,
                    "season": 1,
                    "expected_episode_count": 33,
                    "blockers": ["mp_transfer_history_still_present_use_mp_cleanup"],
                    "stages": [
                        {"stage": "strm_verify", "ok": True},
                        {"stage": "strm_nfo_language_audit", "ok": True},
                        {"stage": "emby_media_updated_verify", "ok": True},
                        {"stage": "no_hash_local_absent_noop_verify", "ok": False},
                    ],
                }
            ],
        }
        cleanup_execute = {
            "mode": "cloud-complete-cleanup-execute",
            "ok": True,
            "results": [
                {
                    "title": "扫毒风暴",
                    "tmdbid": 292575,
                    "season": 1,
                    "ok": True,
                    "blockers": [],
                    "verify": {
                        "mode": "mp-cleanup-verify",
                        "title": "扫毒风暴",
                        "ok": True,
                        "expected": {"tmdbid": 292575, "season": 1, "episode_count": 33},
                        "mp_transfer_history": {"records_matched": 0},
                        "qbittorrent": {"matched_count": 0},
                        "filesystem": {
                            "source_roots": [{"path": "/example/source/saodu", "exists": False}],
                            "destination_roots": [{"path": "/example/hlink/TV/扫毒风暴 (2025) {tmdbid=292575}/Season 01", "exists": False}],
                        },
                        "strm": {
                            "roots": [{"path": "/example/strm/series/扫毒风暴 (2025) {tmdbid=292575}/Season 1", "exists": True}],
                            "combined": {"episode_count": 33, "episode_min": 1, "episode_max": 33, "missing_in_range": []},
                        },
                        "blockers": [],
                    },
                }
            ],
        }

        report = build_batch_review_report(
            batch_plan,
            finalize_run_reports=[finalize_report],
            post_cleanup_reports=[cleanup_execute],
        )

        self.assertEqual(report["decision_counts"]["done_cleanup_verified"], 1)
        item = report["items"][0]
        self.assertEqual(item["decision"], "done_cleanup_verified")
        self.assertEqual(item["finalize_status"], "failed_cleanup_preview")
        self.assertEqual(item["post_cleanup_status"], "cleanup_executed_verified")
        self.assertIn("cloud-complete-cleanup-execute", item["post_cleanup_reports"])
        self.assertIn("batch-finalize-run:strm_nfo_language_audit", item["post_cleanup_reports"])
        self.assertIn("batch-finalize-run:emby_media_updated_verify", item["post_cleanup_reports"])
        self.assertIn("已完成清理", item["post_cleanup_result"])

    def test_batch_review_report_combines_finalize_gates_with_hlink_orphan_execute(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "state": "planned_validation_then_cleanup",
                    "title": "9号秘事",
                    "tmdbid": 61746,
                    "season": 3,
                    "cloud_status": "cloud_strm_complete",
                    "expected_episode_count": 6,
                }
            ],
        }
        finalize_report = {
            "mode": "batch-finalize-run",
            "items": [
                {
                    "status": "failed_cleanup_execute",
                    "title": "9号秘事",
                    "tmdbid": 61746,
                    "season": 3,
                    "expected_episode_count": 6,
                    "blockers": ["hlink_delete_failed"],
                    "stages": [
                        {"stage": "strm_verify", "ok": True},
                        {"stage": "strm_nfo_language_audit", "ok": True},
                        {"stage": "emby_media_updated_verify", "ok": True},
                        {"stage": "cloud_hlink_cleanup_execute", "ok": False, "blockers": ["hlink_delete_failed"]},
                    ],
                }
            ],
        }
        orphan_execute = {
            "mode": "cloud-hlink-orphan-cleanup-execute",
            "title": "9号秘事",
            "ok": True,
            "approved": True,
            "current_precheck": {
                "mode": "cloud-hlink-orphan-cleanup-preview",
                "title": "9号秘事",
                "ok": True,
                "ready_for_execute": True,
                "expected": {
                    "tmdbid": 61746,
                    "episode_count": 6,
                    "episode_min": 1,
                    "episode_max": 6,
                    "required_target_prefix": "/已整理/series/9号秘事 (2014) {tmdbid=61746}/Season 3",
                },
                "qbittorrent": {"linked_count": 0, "hashes": []},
                "filesystem": {"source_roots": []},
                "strm": {
                    "mode": "strm-verify",
                    "title": "9号秘事",
                    "ok": True,
                    "expected": {
                        "episode_count": 6,
                        "episode_min": 1,
                        "episode_max": 6,
                        "required_target_prefix": "/已整理/series/9号秘事 (2014) {tmdbid=61746}/Season 3",
                    },
                    "strm": {
                        "roots": [
                            {
                                "path": "/example/mv3/strm/series/9号秘事 (2014) {tmdbid=61746}/Season 3",
                                "exists": True,
                            }
                        ],
                        "combined": {"episode_count": 6, "episode_min": 1, "episode_max": 6, "missing_in_range": []},
                    },
                    "blockers": [],
                },
                "blockers": [],
            },
            "hlink_delete": {
                "path": "/example/hlink/TV/9号秘事 (2014) {tmdbid=61746}/Season 03",
                "ok": True,
            },
            "verification": {
                "ok": True,
                "hlink_exists": False,
                "strm": {
                    "mode": "strm-verify",
                    "title": "9号秘事",
                    "ok": True,
                    "expected": {
                        "episode_count": 6,
                        "episode_min": 1,
                        "episode_max": 6,
                        "required_target_prefix": "/已整理/series/9号秘事 (2014) {tmdbid=61746}/Season 3",
                    },
                    "strm": {
                        "roots": [
                            {
                                "path": "/example/mv3/strm/series/9号秘事 (2014) {tmdbid=61746}/Season 3",
                                "exists": True,
                            }
                        ],
                        "combined": {"episode_count": 6, "episode_min": 1, "episode_max": 6, "missing_in_range": []},
                    },
                    "blockers": [],
                },
                "blockers": [],
            },
            "blockers": [],
        }

        report = build_batch_review_report(
            batch_plan,
            finalize_run_reports=[finalize_report],
            post_cleanup_reports=[orphan_execute],
        )

        self.assertEqual(report["decision_counts"]["done_cleanup_verified"], 1)
        item = report["items"][0]
        self.assertEqual(item["decision"], "done_cleanup_verified")
        self.assertEqual(item["finalize_status"], "failed_cleanup_execute")
        self.assertEqual(item["post_cleanup_status"], "cleanup_executed_verified")
        self.assertIn("cloud-hlink-orphan-cleanup-execute", item["post_cleanup_reports"])
        self.assertIn("batch-finalize-run:strm_nfo_language_audit", item["post_cleanup_reports"])
        self.assertIn("batch-finalize-run:emby_media_updated_verify", item["post_cleanup_reports"])
        self.assertIn("STRM 6/6 完整", item["post_cleanup_result"])

    def test_batch_review_report_treats_qb_orphan_missing_hash_as_noop_gate(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "state": "planned_validation_then_cleanup",
                    "title": "操控游戏",
                    "tmdbid": 239385,
                    "season": 1,
                    "cloud_status": "cloud_strm_complete",
                    "expected_episode_count": 12,
                }
            ],
        }
        qb_orphan = {
            "mode": "qb-orphan-torrent-cleanup-preview",
            "title": "操控游戏",
            "ok": False,
            "expected": {
                "tmdbid": 239385,
                "qb_hashes": ["a1f4304756793fee07f540aa9c6d396de4c5062a"],
                "required_target_prefix": "/已整理/series/操控游戏 (2025) {tmdbid=239385}/Season 1",
                "episode_count": 12,
            },
            "moviepilot": {"matched_count": 0},
            "qbittorrent": {
                "matched_count": 0,
                "missing_hashes": ["a1f4304756793fee07f540aa9c6d396de4c5062a"],
            },
            "filesystem": {
                "source_roots": [{"path": "/example/source/manipulated", "exists": False}],
                "hlink_roots": [{"path": "/example/hlink/manipulated", "exists": False}],
            },
            "strm": {
                "ok": True,
                "strm": {
                    "roots": [{"path": "/example/mv3/strm/series/操控游戏 (2025) {tmdbid=239385}/Season 1"}],
                    "combined": {"episode_count": 12, "missing_in_range": []},
                },
            },
            "blockers": ["qb_torrent_not_found"],
        }
        nfo_audit = {
            "mode": "strm-nfo-language-audit",
            "ok": True,
            "roots": [{"path": "/example/mv3/strm/series/操控游戏 (2025) {tmdbid=239385}/Season 1"}],
            "summary": {"nfo_count": 13, "suspect_english_count": 0},
            "blockers": [],
        }
        emby_verify = {
            "mode": "emby-media-updated",
            "title": "操控游戏",
            "ok": True,
            "verification": {
                "strm_paths": [{"prefix": "/example/service/strm/series/操控游戏 (2025) {tmdbid=239385}/Season 1"}],
                "strm": {"episode_count": 12, "missing_in_range": []},
                "totals": {"stale_records": 0, "strm_records": 12},
                "blockers": [],
            },
            "blockers": [],
        }

        report = build_batch_review_report(batch_plan, post_cleanup_reports=[qb_orphan, nfo_audit, emby_verify])
        item = report["items"][0]

        self.assertEqual(item["decision"], "done_cleanup_verified")
        self.assertEqual(item["post_cleanup_status"], "cleanup_executed_verified")
        self.assertIn("qB 种子不存在", item["post_cleanup_result"])
        self.assertIn("qb-orphan-torrent-cleanup-preview", item["post_cleanup_reports"])

    def test_batch_review_report_uses_no_hash_local_absent_verify_as_cleanup_gate(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "state": "planned_validation_then_cleanup",
                    "title": "主角",
                    "tmdbid": 300001,
                    "season": 1,
                    "cloud_status": "cloud_strm_complete",
                    "expected_episode_count": 48,
                }
            ],
        }
        no_hash_verify = {
            "mode": "no-hash-local-absent-verify",
            "title": "主角",
            "ok": True,
            "expected": {
                "tmdbid": 300001,
                "season": 1,
                "required_target_prefix": "/已整理/series/主角 (2025) {tmdbid=300001}/Season 01",
                "episode_count": 48,
            },
            "moviepilot": {"matched_count": 0},
            "qbittorrent": {"matched_count": 0, "path_match_count": 0, "title_match_count": 0},
            "filesystem": {
                "source_roots": [{"path": "/example/source/主角", "exists": False}],
                "hlink_roots": [{"path": "/example/hlink/主角", "exists": False}],
            },
            "strm": {
                "ok": True,
                "strm": {
                    "roots": [{"path": "/example/mv3/strm/series/主角 (2025) {tmdbid=300001}/Season 01"}],
                    "combined": {"episode_count": 48, "missing_in_range": []},
                },
            },
            "blockers": [],
        }
        nfo_audit = {
            "mode": "strm-nfo-language-audit",
            "ok": True,
            "roots": [{"path": "/example/mv3/strm/series/主角 (2025) {tmdbid=300001}/Season 01"}],
            "summary": {"nfo_count": 49, "suspect_english_count": 0},
            "blockers": [],
        }
        emby_verify = {
            "mode": "emby-media-updated",
            "title": "主角",
            "ok": True,
            "verification": {
                "strm_paths": [{"prefix": "/example/service/strm/series/主角 (2025) {tmdbid=300001}/Season 01"}],
                "strm": {"episode_count": 48, "missing_in_range": []},
                "totals": {"stale_records": 0, "strm_records": 48},
                "blockers": [],
            },
            "blockers": [],
        }

        report = build_batch_review_report(batch_plan, post_cleanup_reports=[no_hash_verify, nfo_audit, emby_verify])
        item = report["items"][0]

        self.assertEqual(item["decision"], "done_cleanup_verified")
        self.assertEqual(item["post_cleanup_status"], "cleanup_executed_verified")
        self.assertIn("no-hash-local-absent-verify", item["post_cleanup_reports"])

    def test_batch_review_report_treats_empty_hlink_cleanup_as_partial_gate(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [{"bucket": AUTO_CLEANUP, "title": "罚罪2", "tmdbid": 296146, "season": 1}],
        }
        empty_hlink = {
            "mode": "hlink-empty-root-cleanup",
            "title": "罚罪2 Season 01",
            "ok": True,
            "expected": {"tmdbid": 296146},
            "hlink": {"path": "/example/hlink/TV/罚罪2 (2025) {tmdbid=296146}/Season 01", "exists": True},
            "delete": {"ok": True},
            "blockers": [],
        }

        report = build_batch_review_report(batch_plan, post_cleanup_reports=[empty_hlink])
        item = report["items"][0]

        self.assertEqual(item["decision"], "ready_for_finalize_gates")
        self.assertEqual(item["post_cleanup_status"], "post_cleanup_gates_partial")
        self.assertIn("qB 清理", item["post_cleanup_result"])
        self.assertNotIn("hlink 删除", item["post_cleanup_result"])
        self.assertIn("hlink-empty-root-cleanup", item["post_cleanup_reports"])

    def test_batch_review_report_refreshes_partial_gate_result_after_merging_more_evidence(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [{"bucket": AUTO_CLEANUP, "title": "罚罪2", "tmdbid": 296146, "season": 1}],
        }
        empty_hlink = {
            "mode": "hlink-empty-root-cleanup",
            "title": "罚罪2 Season 01",
            "ok": True,
            "expected": {"tmdbid": 296146},
            "hlink": {"path": "/example/hlink/TV/罚罪2 (2025) {tmdbid=296146}/Season 01", "exists": True},
            "delete": {"ok": True},
            "blockers": [],
        }
        strm_verify = {
            "mode": "strm-verify",
            "title": "罚罪2",
            "ok": True,
            "expected": {
                "required_target_prefix": "/已整理/series/罚罪2 (2025) {tmdbid=296146}/Season 1",
                "episode_count": 40,
            },
            "strm": {
                "roots": [{"path": "/example/mv3/strm/series/罚罪2 (2025) {tmdbid=296146}/Season 1"}],
                "combined": {"episode_count": 40, "missing_in_range": []},
            },
            "blockers": [],
        }
        nfo_audit = {
            "mode": "strm-nfo-language-audit",
            "ok": True,
            "roots": [{"path": "/example/mv3/strm/series/罚罪2 (2025) {tmdbid=296146}/Season 1"}],
            "summary": {"nfo_count": 41, "suspect_english_count": 0},
            "blockers": [],
        }
        emby_verify = {
            "mode": "emby-media-updated",
            "title": "罚罪2",
            "ok": True,
            "verification": {
                "strm_paths": [{"prefix": "/example/service/strm/series/罚罪2 (2025) {tmdbid=296146}/Season 1"}],
                "strm": {"episode_count": 40, "missing_in_range": []},
                "totals": {"stale_records": 0, "strm_records": 40},
                "blockers": [],
            },
            "blockers": [],
        }

        report = build_batch_review_report(
            batch_plan,
            post_cleanup_reports=[empty_hlink, strm_verify, nfo_audit, emby_verify],
        )
        item = report["items"][0]

        self.assertEqual(item["post_cleanup_status"], "post_cleanup_gates_partial")
        self.assertIn("qB 清理", item["post_cleanup_result"])
        self.assertIn("source 删除", item["post_cleanup_result"])
        self.assertNotIn("hlink 删除", item["post_cleanup_result"])
        self.assertNotIn("STRM 完整性", item["post_cleanup_result"])
        self.assertNotIn("NFO 中文审计", item["post_cleanup_result"])
        self.assertNotIn("Emby 验证", item["post_cleanup_result"])

    def test_batch_review_report_keeps_partial_post_cleanup_gates_unverified(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_CLEANUP,
                    "title": "夫妻的世界",
                    "tmdbid": 96164,
                    "season": 1,
                }
            ],
        }
        mp_verify = {
            "mode": "mp-cleanup-verify",
            "title": "夫妻的世界",
            "ok": True,
            "expected": {"tmdbid": 96164, "season": 1, "episode_count": 16},
            "mp_transfer_history": {"records_matched": 0},
            "qbittorrent": {"matched_count": 0},
            "filesystem": {
                "source_roots": [{"exists": False}],
                "destination_roots": [{"exists": False}],
            },
            "strm": {"combined": {"episode_count": 16, "missing_in_range": []}},
            "blockers": [],
        }

        report = build_batch_review_report(batch_plan, post_cleanup_reports=[mp_verify])
        item = report["items"][0]

        self.assertEqual(item["decision"], "ready_for_finalize_gates")
        self.assertNotEqual(item["post_cleanup_status"], "cleanup_executed_verified")
        self.assertIn("NFO", item["post_cleanup_result"])

    def test_filter_batch_plan_by_review_keeps_selected_decision_only(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "settings": {"cloud_root": "/已整理/series"},
            "items": [
                {"bucket": AUTO_CLEANUP, "title": "西部世界", "tmdbid": 63247, "season": 1},
                {"bucket": AUTO_CLEANUP, "title": "主角", "tmdbid": 284110, "season": 1},
                {"bucket": MANUAL_REVIEW, "title": "基地", "tmdbid": 93740, "season": 1},
            ],
        }
        review_report = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {"decision": "ready_for_finalize_gates", "title": "西部世界", "tmdbid": 63247, "season": 1},
                {"decision": "done_cleanup_verified", "title": "主角", "tmdbid": 284110, "season": 1},
                {"decision": "manual_review_required", "title": "基地", "tmdbid": 93740, "season": 1},
            ],
        }

        filtered = filter_batch_plan_by_review(batch_plan, review_report)

        self.assertEqual(filtered["mode"], "readonly-batch-state-plan")
        self.assertEqual(filtered["source_mode"], "readonly-batch-plan-filter")
        self.assertEqual(filtered["planned_items"], 1)
        self.assertEqual(filtered["bucket_counts"], {AUTO_CLEANUP: 1})
        self.assertEqual(filtered["selected_decision_counts"], {"ready_for_finalize_gates": 1})
        self.assertEqual(filtered["items"][0]["title"], "西部世界")
        self.assertEqual(filtered["items"][0]["review_decision"], "ready_for_finalize_gates")
        self.assertEqual(len(filtered["filter_skipped_items"]), 2)

    def test_filter_batch_plan_by_review_applies_manual_exclusions(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {"bucket": AUTO_CLEANUP, "title": "真相捕捉", "tmdbid": 93166, "season": 3},
                {"bucket": AUTO_CLEANUP, "title": "西部世界", "tmdbid": 63247, "season": 1},
            ],
        }
        review_report = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {"decision": "ready_for_finalize_gates", "title": "真相捕捉", "tmdbid": 93166, "season": 3},
                {"decision": "ready_for_finalize_gates", "title": "西部世界", "tmdbid": 63247, "season": 1},
            ],
        }

        filtered = filter_batch_plan_by_review(
            batch_plan,
            review_report,
            manual_exclusions=normalize_manual_exclusions(
                {
                    "manual_exclusions": [
                        {
                            "title": "真相捕捉",
                            "tmdbid": 93166,
                            "season": 3,
                            "reason": "manual_exclusion:subtitle_not_available",
                        }
                    ]
                }
            ),
        )

        self.assertEqual(filtered["planned_items"], 1)
        self.assertEqual(filtered["items"][0]["title"], "西部世界")
        skipped = filtered["filter_skipped_items"][0]
        self.assertEqual(skipped["filter_skip_reason"], "manual_exclusion")
        self.assertEqual(skipped["bucket"], MANUAL_EXCLUSION)

    def test_filter_batch_plan_by_review_accepts_global_coverage_report(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {"bucket": AUTO_CLEANUP, "title": "西部世界", "tmdbid": 63247, "season": 1},
                {"bucket": AUTO_CLEANUP, "title": "主角", "tmdbid": 284110, "season": 1},
                {"bucket": MANUAL_REVIEW, "title": "基地", "tmdbid": 93740, "season": 1},
            ],
        }
        coverage_report = {
            "mode": "readonly-batch-global-coverage-report",
            "items": [
                {"coverage": "ready_for_finalize_gates", "title": "西部世界", "tmdbid": 63247, "season": 1},
                {"coverage": "done_cleanup_verified", "title": "主角", "tmdbid": 284110, "season": 1},
                {"review_decision": "manual_review_required", "title": "基地", "tmdbid": 93740, "season": 1},
            ],
        }

        filtered = filter_batch_plan_by_review(batch_plan, coverage_report)

        self.assertEqual(filtered["planned_items"], 1)
        self.assertEqual(filtered["selected_decision_counts"], {"ready_for_finalize_gates": 1})
        self.assertEqual(filtered["items"][0]["title"], "西部世界")
        self.assertEqual(filtered["items"][0]["review_decision"], "ready_for_finalize_gates")
        self.assertEqual(filtered["filter_skipped_items"][0]["filter_skip_reason"], "decision_not_selected")

    def test_cli_writes_batch_review_report_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            batch = tmp_path / "batch.json"
            finalize = tmp_path / "finalize.json"
            transfer = tmp_path / "transfer.json"
            post_cleanup = tmp_path / "post-cleanup.json"
            output = tmp_path / "review.csv"
            batch.write_text(
                json.dumps(
                    {
                        "mode": "readonly-batch-state-plan",
                        "items": [
                            {
                                "bucket": AUTO_CLEANUP,
                                "state": "planned_validation_then_cleanup",
                                "title": "兄弟连",
                                "tmdbid": 4613,
                                "season": 1,
                                "cloud_status": "cloud_strm_complete",
                                "expected_episode_count": 10,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            finalize.write_text(
                json.dumps(
                    {
                        "mode": "batch-finalize-run",
                        "items": [
                            {
                                "status": "failed_cleanup_preview",
                                "title": "兄弟连",
                                "tmdbid": 4613,
                                "season": 1,
                                "blockers": ["source_root_check_failed"],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            transfer.write_text(
                json.dumps(
                    {
                        "mode": "batch-transfer-run",
                        "items": [
                            {
                                "status": "failed_receive",
                                "title": "亦舞之城",
                                "tmdbid": 263218,
                                "season": 1,
                                "blockers": ["receive_failed"],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            post_cleanup.write_text(
                json.dumps(
                    {
                        "mode": "cleanup-summary-20260630",
                        "items": [
                            {
                                "title": "兄弟连 (2001) {tmdbid=4613} Season 01",
                                "status": "manual_review_required",
                                "result_zh": "未清理：source root 有未覆盖视频",
                                "qb_remaining": "unknown",
                                "hlink_exists": "true",
                                "source_exists": "true_with_extra_sp",
                                "strm_ok": "true",
                                "nfo_ok": "true",
                                "emby_ok": "true",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            exit_code = main(
                [
                    "batch-review-report",
                    "--batch-plan",
                    str(batch),
                    "--transfer-run-report",
                    str(transfer),
                    "--finalize-run-report",
                    str(finalize),
                    "--post-cleanup-report",
                    str(post_cleanup),
                    "--format",
                    "csv",
                    "--output",
                    str(output),
                ]
            )
            rendered = output.read_text(encoding="utf-8")

        self.assertEqual(exit_code, 0)
        self.assertIn("blocked_after_finalize_gates", rendered)
        self.assertIn("source_root_check_failed", rendered)
        self.assertIn("manual_review_required", rendered)

    def test_cli_batch_review_report_preserves_prior_review_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            batch = tmp_path / "batch.json"
            preview = tmp_path / "preview.json"
            prior = tmp_path / "prior-review.json"
            output = tmp_path / "review.json"
            batch.write_text(
                json.dumps(
                    {
                        "mode": "readonly-batch-state-plan",
                        "items": [
                            {
                                "bucket": AUTO_TRANSFER,
                                "title": "旧失败剧",
                                "tmdbid": 111,
                                "season": 1,
                                "candidate_diagnostics": {
                                    "best_candidate": {
                                        "title": "旧失败剧 全12集",
                                        "score": 75,
                                        "search_index": 3,
                                        "search_keyword": "旧失败剧",
                                    }
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            preview.write_text(
                json.dumps(
                    {
                        "mode": "readonly-batch-mv3-share-preview",
                        "items": [{"status": "planned_preview", "title": "旧失败剧", "tmdbid": 111, "season": 1}],
                    }
                ),
                encoding="utf-8",
            )
            prior.write_text(
                json.dumps(
                    {
                        "mode": "readonly-batch-human-review-report",
                        "items": [
                            {
                                "decision": "manual_review_preview_blocked",
                                "title": "旧失败剧",
                                "tmdbid": 111,
                                "season": 1,
                                "reason_summary": "share_selection_missing",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            exit_code = main(
                [
                    "batch-review-report",
                    "--batch-plan",
                    str(batch),
                    "--share-preview-report",
                    str(preview),
                    "--prior-review-report",
                    str(prior),
                    "--format",
                    "json",
                    "--output",
                    str(output),
                ]
            )
            report = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(exit_code, 0)
        self.assertEqual(report["decision_counts"], {"manual_review_preview_blocked": 1})
        self.assertEqual(report["items"][0]["prior_review_decision"], "manual_review_preview_blocked")

    def test_cli_writes_batch_plan_filter_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            batch = tmp_path / "batch.json"
            review = tmp_path / "review.json"
            output = tmp_path / "filtered.json"
            batch.write_text(
                json.dumps(
                    {
                        "mode": "readonly-batch-state-plan",
                        "items": [
                            {"bucket": AUTO_CLEANUP, "title": "西部世界", "tmdbid": 63247, "season": 1},
                            {"bucket": AUTO_CLEANUP, "title": "主角", "tmdbid": 284110, "season": 1},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            review.write_text(
                json.dumps(
                    {
                        "mode": "readonly-batch-human-review-report",
                        "items": [
                            {"decision": "ready_for_finalize_gates", "title": "西部世界", "tmdbid": 63247, "season": 1},
                            {"decision": "done_cleanup_verified", "title": "主角", "tmdbid": 284110, "season": 1},
                        ],
                    }
                ),
                encoding="utf-8",
            )

            exit_code = main(
                [
                    "batch-plan-filter",
                    "--batch-plan",
                    str(batch),
                    "--review-report",
                    str(review),
                    "--format",
                    "json",
                    "--output",
                    str(output),
                ]
            )
            data = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(exit_code, 0)
        self.assertEqual(data["planned_items"], 1)
        self.assertEqual(data["items"][0]["tmdbid"], 63247)

    def test_cli_writes_batch_plan_from_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cloud = tmp_path / "cloud.json"
            share_a = tmp_path / "share-a.json"
            share_b = tmp_path / "share-b.json"
            output = tmp_path / "batch.json"
            cloud.write_text(
                json.dumps(
                    {
                        "mode": "readonly-cloud-check",
                        "items": [
                            {
                                "status": "needs_identity_review",
                                "title": "未知剧",
                                "tmdbid": 0,
                                "season": 0,
                                "size_bytes": 100,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            share_a.write_text(json.dumps({"mode": "readonly-mv3-share-search-plan", "items": []}), encoding="utf-8")
            share_b.write_text(json.dumps({"mode": "readonly-mv3-share-search-plan", "items": []}), encoding="utf-8")
            cleanup_preview = tmp_path / "cleanup-preview.json"
            cleanup_preview.write_text(json.dumps({"expected_tmdbid": 1, "expected_season": 1, "ok": False}), encoding="utf-8")

            exit_code = main(
                [
                    "batch-plan",
                    "--cloud-report",
                    str(cloud),
                    "--share-search-plan",
                    str(share_a),
                    "--share-search-plan",
                    str(share_b),
                    "--cleanup-preview-report",
                    str(cleanup_preview),
                    "--format",
                    "json",
                    "--output",
                    str(output),
                ]
            )
            data = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(exit_code, 0)
        self.assertEqual(data["mode"], "readonly-batch-state-plan")
        self.assertEqual(data["settings"]["share_search_plan_count"], 2)
        self.assertEqual(data["settings"]["cleanup_preview_report_count"], 1)
        self.assertEqual(data["items"][0]["bucket"], MANUAL_REVIEW)


class BatchSharePreviewTest(unittest.TestCase):
    def test_default_preview_buckets_include_auto_transfer_and_manual_review(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_TRANSFER,
                    "title": "夫妻的世界",
                    "tmdbid": 96164,
                    "season": 1,
                    "expected_episode_count": 16,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 1,
                            "search_keyword": "夫妻的世界",
                            "title": "夫妻的世界 全16集",
                            "score": 80,
                            "blockers": [],
                        }
                    },
                },
                {
                    "bucket": MANUAL_REVIEW,
                    "title": "鱿鱼游戏",
                    "tmdbid": 93405,
                    "season": 1,
                    "expected_episode_count": 9,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 11,
                            "search_keyword": "鱿鱼游戏 Season 01",
                            "title": "鱿鱼游戏 第一季",
                            "score": 55,
                            "blockers": ["episode_coverage_unclear"],
                        }
                    },
                },
            ],
        }

        report = build_batch_share_preview_plan(batch_plan, env_file="/safe/.env", limit=10)

        self.assertEqual(report["settings"]["buckets"], [AUTO_TRANSFER, MANUAL_REVIEW])
        self.assertEqual(report["executable_preview_items"], 2)
        self.assertEqual([item["status"] for item in report["items"]], ["planned_preview", "planned_preview"])

    def test_builds_dry_run_preview_plan_for_episode_unclear_candidate(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": MANUAL_REVIEW,
                    "title": "折腰 (2025) {tmdbid=246}",
                    "tmdbid": 246,
                    "season": 1,
                    "expected_episode_count": 36,
                    "expected_episodes": list(range(1, 37)),
                    "cloud_media_path": "/已整理/series/折腰 (2025) {tmdbid=246}/Season 1",
                    "cloud_title_path": "/已整理/series/折腰 (2025) {tmdbid=246}",
                    "required_target_prefix": "/已整理/series/折腰 (2025) {tmdbid=246}",
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 4,
                            "search_keyword": "折腰",
                            "title": "名称: 折腰 (2025) 4K",
                            "score": 65,
                            "size_delta_ratio": 0.24,
                            "blockers": ["episode_coverage_unclear"],
                        }
                    },
                },
                {
                    "bucket": MANUAL_REVIEW,
                    "title": "怪奇物语",
                    "tmdbid": 66732,
                    "season": 4,
                    "expected_episode_count": 9,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 8,
                            "search_keyword": "怪奇物语 Season 04",
                            "title": "怪奇物语：1985故事集 S01E01-E10",
                            "score": 80,
                            "blockers": ["season_mismatch"],
                        }
                    },
                },
            ],
        }

        report = build_batch_share_preview_plan(batch_plan, env_file="/safe/.env", limit=10)

        self.assertEqual(report["executable_preview_items"], 1)
        ready = report["items"][0]
        blocked = report["items"][1]
        self.assertEqual(ready["status"], "planned_preview")
        self.assertEqual(ready["cloud_media_path"], "/已整理/series/折腰 (2025) {tmdbid=246}/Season 1")
        self.assertEqual(ready["cloud_title_path"], "/已整理/series/折腰 (2025) {tmdbid=246}")
        self.assertEqual(ready["required_target_prefix"], "/已整理/series/折腰 (2025) {tmdbid=246}")
        self.assertIn("mv3-share-preview", ready["command"])
        self.assertIn("--expected-episode 1,2,3", ready["command"])
        self.assertEqual(blocked["status"], "skipped_preview")
        self.assertIn("best_candidate_blocked:season_mismatch", blocked["skip_reasons"])
        rendered = render_batch_share_preview_report(report, "markdown")
        self.assertIn("Batch MV3 Share Preview", rendered)
        self.assertIn("折腰", rendered)

    def test_preview_plan_skips_rows_blocked_by_prior_review(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": MANUAL_REVIEW,
                    "title": "半成品剧",
                    "tmdbid": 2468,
                    "season": 1,
                    "expected_episode_count": 12,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 2,
                            "search_keyword": "半成品剧",
                            "title": "半成品剧 S01E01-E12",
                            "score": 75,
                            "blockers": ["episode_coverage_unclear"],
                        }
                    },
                },
                {
                    "bucket": MANUAL_REVIEW,
                    "title": "可预览剧",
                    "tmdbid": 1357,
                    "season": 1,
                    "expected_episode_count": 8,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 1,
                            "search_keyword": "可预览剧",
                            "title": "可预览剧 S01E01-E08",
                            "score": 75,
                            "blockers": ["episode_coverage_unclear"],
                        }
                    },
                },
            ],
        }
        review_report = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "manual_review_transfer_failed",
                    "title": "半成品剧",
                    "tmdbid": 2468,
                    "season": 1,
                    "next_action": "转存或整理失败；换分享源/重新搜索后再跑，不要清理本地",
                }
            ],
        }

        report = build_batch_share_preview_plan(batch_plan, env_file="/safe/.env", limit=10, review_reports=[review_report])

        blocked, ready = report["items"]
        self.assertEqual(report["settings"]["review_report_count"], 1)
        self.assertEqual(report["executable_preview_items"], 1)
        self.assertEqual(blocked["status"], "skipped_preview")
        self.assertEqual(blocked["review_decision"], "manual_review_transfer_failed")
        self.assertIn("review_decision_blocked:manual_review_transfer_failed", blocked["skip_reasons"])
        self.assertEqual(ready["status"], "planned_preview")

    def test_preview_plan_allows_changed_candidate_after_prior_preview_block(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_TRANSFER,
                    "title": "隐秘的角落",
                    "tmdbid": 104960,
                    "season": 1,
                    "expected_episode_count": 12,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 4,
                            "search_keyword": "隐秘的角落",
                            "title": "隐秘的角落.全12集.2020.1080P",
                            "score": 70,
                            "size_delta_ratio": 0.11,
                            "blockers": [],
                        }
                    },
                }
            ],
        }
        prior_review = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "manual_review_preview_blocked",
                    "title": "隐秘的角落",
                    "tmdbid": 104960,
                    "season": 1,
                    "best_candidate_title": "隐秘的角落.全12集.2020.2160P",
                    "best_candidate_score": 75,
                    "best_candidate_size_delta_ratio": 0.3134,
                }
            ],
        }

        report = build_batch_share_preview_plan(batch_plan, env_file="/safe/.env", review_reports=[prior_review])
        item = report["items"][0]

        self.assertEqual(item["status"], "planned_preview")
        self.assertTrue(item["review_candidate_changed"])
        self.assertNotIn("review_decision_blocked:manual_review_preview_blocked", item["skip_reasons"])

    def test_preview_plan_retries_next_candidate_after_receive_failed_review(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_TRANSFER,
                    "title": "一饭封神",
                    "tmdbid": 296217,
                    "season": 1,
                    "expected_episode_count": 25,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 7,
                            "search_keyword": "一饭封神",
                            "title": "一饭封神 4K 53.92GB",
                            "channel": "pansou",
                            "score": 95,
                            "size_delta_ratio": 0.0287,
                            "blockers": [],
                        },
                        "top_candidates": [
                            {
                                "search_index": 7,
                                "search_keyword": "一饭封神",
                                "title": "一饭封神 4K 53.92GB",
                                "channel": "pansou",
                                "score": 95,
                                "size_delta_ratio": 0.0287,
                                "blockers": [],
                            },
                            {
                                "search_index": 1,
                                "search_keyword": "一饭封神",
                                "title": "一饭封神 更新至25集 4K",
                                "channel": "pansou",
                                "score": 65,
                                "size_delta_ratio": None,
                                "blockers": [],
                            },
                        ],
                    },
                }
            ],
        }
        failed_review = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "manual_review_transfer_failed",
                    "title": "一饭封神",
                    "tmdbid": 296217,
                    "season": 1,
                    "reason_summary": "failed_receive; receive_failed",
                    "transfer_status": "failed_receive",
                    "transfer_last_stage": "share_receive",
                    "transfer_blockers": "receive_failed",
                    "best_candidate_title": "一饭封神 4K 53.92GB",
                    "best_candidate_score": 95,
                    "best_candidate_size_delta_ratio": 0.0287,
                }
            ],
        }

        report = build_batch_share_preview_plan(batch_plan, env_file="/safe/.env", review_reports=[failed_review])
        item = report["items"][0]

        self.assertEqual(item["status"], "planned_preview")
        self.assertTrue(item["review_candidate_changed"])
        self.assertEqual(item["selection_index"], 1)
        self.assertEqual(item["candidate_title"], "一饭封神 更新至25集 4K")
        self.assertEqual(item["channels"], ["pansou"])
        self.assertIn("--selection-index 1", item["command"])
        self.assertIn("--channel pansou", item["command"])
        self.assertNotIn("review_decision_blocked:manual_review_transfer_failed", item["skip_reasons"])

    def test_preview_plan_does_not_retry_organize_failed_candidate(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_TRANSFER,
                    "title": "法证先锋",
                    "tmdbid": 286997,
                    "season": 2,
                    "expected_episode_count": 30,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 4,
                            "search_keyword": "法证先锋",
                            "title": "法证先锋 第二季",
                            "score": 80,
                            "size_delta_ratio": 0.02,
                            "blockers": [],
                        },
                        "top_candidates": [
                            {"search_index": 4, "search_keyword": "法证先锋", "title": "法证先锋 第二季", "score": 80},
                            {"search_index": 5, "search_keyword": "法证先锋", "title": "法证先锋 S02 备用", "score": 70},
                        ],
                    },
                }
            ],
        }
        failed_review = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "manual_review_transfer_failed",
                    "title": "法证先锋",
                    "tmdbid": 286997,
                    "season": 2,
                    "reason_summary": "failed_organize_transfer; strm_written_to_unrecognized_root",
                    "transfer_status": "failed_organize_transfer",
                    "transfer_blockers": "strm_written_to_unrecognized_root",
                    "best_candidate_title": "法证先锋 第二季",
                    "best_candidate_score": 80,
                    "best_candidate_size_delta_ratio": 0.02,
                }
            ],
        }

        report = build_batch_share_preview_plan(batch_plan, env_file="/safe/.env", review_reports=[failed_review])
        item = report["items"][0]

        self.assertEqual(item["status"], "skipped_preview")
        self.assertFalse(item["review_candidate_changed"])
        self.assertIn("review_decision_blocked:manual_review_transfer_failed", item["skip_reasons"])

    def test_preview_plan_keeps_same_candidate_blocked_after_prior_preview_block(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_TRANSFER,
                    "title": "隐秘的角落",
                    "tmdbid": 104960,
                    "season": 1,
                    "expected_episode_count": 12,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 3,
                            "search_keyword": "隐秘的角落",
                            "title": "隐秘的角落.全12集.2020.2160P",
                            "score": 75,
                            "size_delta_ratio": 0.3134,
                            "blockers": [],
                        }
                    },
                }
            ],
        }
        prior_review = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "manual_review_preview_blocked",
                    "title": "隐秘的角落",
                    "tmdbid": 104960,
                    "season": 1,
                    "best_candidate_title": "隐秘的角落.全12集.2020.2160P",
                    "best_candidate_score": 75,
                    "best_candidate_size_delta_ratio": 0.3134,
                }
            ],
        }

        report = build_batch_share_preview_plan(batch_plan, env_file="/safe/.env", review_reports=[prior_review])
        item = report["items"][0]

        self.assertEqual(item["status"], "skipped_preview")
        self.assertFalse(item["review_candidate_changed"])
        self.assertIn("review_decision_blocked:manual_review_preview_blocked", item["skip_reasons"])

    def test_preview_plan_never_reruns_finalize_blocked_rows_from_review(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_TRANSFER,
                    "title": "兄弟连",
                    "tmdbid": 4613,
                    "season": 1,
                    "expected_episode_count": 10,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 6,
                            "search_keyword": "兄弟连",
                            "title": "兄弟连 新候选",
                            "score": 90,
                            "size_delta_ratio": 0.01,
                            "blockers": [],
                        }
                    },
                }
            ],
        }
        prior_review = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "blocked_after_finalize_gates",
                    "title": "兄弟连",
                    "tmdbid": 4613,
                    "season": 1,
                    "best_candidate_title": "兄弟连 旧候选",
                    "best_candidate_score": 60,
                    "best_candidate_size_delta_ratio": 0.4,
                }
            ],
        }

        report = build_batch_share_preview_plan(batch_plan, env_file="/safe/.env", review_reports=[prior_review])
        item = report["items"][0]

        self.assertEqual(item["status"], "skipped_preview")
        self.assertTrue(item["review_candidate_changed"])
        self.assertIn("review_decision_blocked:blocked_after_finalize_gates", item["skip_reasons"])

    def test_review_preserves_prior_decision_when_preview_skips_from_review(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": MANUAL_REVIEW,
                    "title": "半成品剧",
                    "tmdbid": 2468,
                    "season": 1,
                    "expected_episode_count": 12,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 2,
                            "search_keyword": "半成品剧",
                            "title": "半成品剧 S01E01-E12",
                            "score": 75,
                            "blockers": ["episode_coverage_unclear"],
                        }
                    },
                }
            ],
        }
        prior_review = {
            "mode": "readonly-batch-human-review-report",
            "items": [{"decision": "manual_review_transfer_failed", "title": "半成品剧", "tmdbid": 2468, "season": 1}],
        }
        preview = build_batch_share_preview_plan(batch_plan, env_file="/safe/.env", review_reports=[prior_review])

        review = build_batch_review_report(batch_plan, share_preview_reports=[preview])

        self.assertEqual(review["decision_counts"], {"manual_review_transfer_failed": 1})
        self.assertEqual(review["items"][0]["decision"], "manual_review_transfer_failed")

    def test_review_preserves_prior_decision_when_limited_preview_does_not_touch_row(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_TRANSFER,
                    "title": "旧失败剧",
                    "tmdbid": 111,
                    "season": 1,
                    "expected_episode_count": 12,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 3,
                            "search_keyword": "旧失败剧",
                            "title": "旧失败剧 全12集",
                            "score": 75,
                            "blockers": [],
                        }
                    },
                },
                {
                    "bucket": AUTO_TRANSFER,
                    "title": "本次预览剧",
                    "tmdbid": 222,
                    "season": 1,
                    "expected_episode_count": 25,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 7,
                            "search_keyword": "本次预览剧",
                            "title": "本次预览剧 全25集",
                            "score": 95,
                            "blockers": [],
                        }
                    },
                },
            ],
        }
        prior_review = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "manual_review_preview_blocked",
                    "title": "旧失败剧",
                    "tmdbid": 111,
                    "season": 1,
                    "reason_summary": "share_selection_missing",
                    "next_action": "人工核对分享内容、缺失集和候选标题",
                    "preview_status": "preview_blocked",
                    "preview_blockers": "share_selection_missing",
                }
            ],
        }
        limited_preview = {
            "mode": "readonly-batch-mv3-share-preview",
            "items": [
                {
                    "status": "planned_preview",
                    "title": "旧失败剧",
                    "tmdbid": 111,
                    "season": 1,
                    "candidate_score": 75,
                },
                {
                    "status": "preview_blocked",
                    "title": "本次预览剧",
                    "tmdbid": 222,
                    "season": 1,
                    "preview_blockers": ["share_selection_missing"],
                    "preview_missing_expected": list(range(1, 26)),
                },
            ],
        }

        review = build_batch_review_report(
            batch_plan,
            share_preview_reports=[limited_preview],
            prior_review_reports=[prior_review],
        )

        self.assertEqual(review["decision_counts"], {"manual_review_preview_blocked": 2})
        old_row = next(item for item in review["items"] if item["tmdbid"] == 111)
        new_row = next(item for item in review["items"] if item["tmdbid"] == 222)
        self.assertEqual(old_row["decision"], "manual_review_preview_blocked")
        self.assertEqual(old_row["prior_review_decision"], "manual_review_preview_blocked")
        self.assertIn("share_selection_missing", old_row["reason_summary"])
        self.assertEqual(new_row["decision"], "manual_review_preview_blocked")
        self.assertNotIn("prior_review_decision", new_row)

    def test_review_keeps_stronger_prior_decision_when_later_review_is_ready_only(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_TRANSFER,
                    "title": "隐秘的角落",
                    "tmdbid": 104960,
                    "season": 1,
                    "expected_episode_count": 12,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 3,
                            "search_keyword": "隐秘的角落",
                            "title": "隐秘的角落.全12集.2020.2160P",
                            "score": 75,
                            "size_delta_ratio": 0.3134,
                            "blockers": [],
                        }
                    },
                }
            ],
        }
        blocked_review = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "manual_review_preview_blocked",
                    "title": "隐秘的角落",
                    "tmdbid": 104960,
                    "season": 1,
                    "reason_summary": "share_selection_missing",
                    "preview_status": "preview_blocked",
                    "preview_blockers": "share_selection_missing",
                    "best_candidate_title": "隐秘的角落.全12集.2020.2160P",
                    "best_candidate_score": 75,
                    "best_candidate_size_delta_ratio": 0.3134,
                }
            ],
        }
        later_limited_review = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "ready_for_share_preview",
                    "title": "隐秘的角落",
                    "tmdbid": 104960,
                    "season": 1,
                    "preview_status": "planned_preview",
                    "best_candidate_title": "隐秘的角落.全12集.2020.2160P",
                    "best_candidate_score": 75,
                    "best_candidate_size_delta_ratio": 0.3134,
                }
            ],
        }

        review = build_batch_review_report(
            batch_plan,
            share_preview_reports=[
                {
                    "mode": "readonly-batch-mv3-share-preview",
                    "items": [{"status": "planned_preview", "title": "隐秘的角落", "tmdbid": 104960, "season": 1}],
                }
            ],
            prior_review_reports=[blocked_review, later_limited_review],
        )

        self.assertEqual(review["decision_counts"], {"manual_review_preview_blocked": 1})
        self.assertEqual(review["items"][0]["decision"], "manual_review_preview_blocked")
        self.assertEqual(review["items"][0]["prior_review_report_index"], 1)
        self.assertIn("share_selection_missing", review["items"][0]["reason_summary"])

    def test_review_preserves_prior_transfer_failure_over_old_preview_ready(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_TRANSFER,
                    "title": "法证先锋",
                    "tmdbid": 286997,
                    "season": 2,
                    "expected_episode_count": 30,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 2,
                            "search_keyword": "法证先锋",
                            "title": "法证先锋 全4季",
                            "score": 50,
                            "blockers": ["episode_coverage_unclear"],
                        }
                    },
                }
            ],
        }
        old_preview_ready = {
            "mode": "readonly-batch-mv3-share-preview",
            "items": [
                {
                    "status": "preview_ready_for_receive",
                    "title": "法证先锋",
                    "tmdbid": 286997,
                    "season": 2,
                    "preview_episode_count": 30,
                }
            ],
        }
        prior_failed = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "manual_review_transfer_failed",
                    "title": "法证先锋",
                    "tmdbid": 286997,
                    "season": 2,
                    "reason_summary": "failed_organize_transfer; strm_written_to_unrecognized_root",
                    "transfer_status": "failed_organize_transfer",
                    "transfer_blockers": "strm_written_to_unrecognized_root",
                }
            ],
        }

        review = build_batch_review_report(
            batch_plan,
            share_preview_reports=[old_preview_ready],
            prior_review_reports=[prior_failed],
        )

        self.assertEqual(review["decision_counts"], {"manual_review_transfer_failed": 1})
        item = review["items"][0]
        self.assertEqual(item["decision"], "manual_review_transfer_failed")
        self.assertEqual(item["preview_status"], "preview_ready_for_receive")
        self.assertEqual(item["transfer_status"], "failed_organize_transfer")
        self.assertEqual(item["prior_review_decision"], "manual_review_transfer_failed")
        self.assertIn("strm_written_to_unrecognized_root", item["reason_summary"])

    def test_review_prefers_later_safety_blocked_preview_over_stale_ready(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": MANUAL_REVIEW,
                    "title": "新闻女王",
                    "tmdbid": 226197,
                    "season": 2,
                    "expected_episode_count": 25,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 4,
                            "search_keyword": "新闻女王",
                            "title": "新闻女王2（2025）全25集 4K SDR 60帧 高码率",
                            "score": 60,
                            "blockers": [],
                        }
                    },
                }
            ],
        }
        stale_ready_preview = {
            "mode": "readonly-batch-mv3-share-preview",
            "items": [
                {
                    "status": "preview_ready_for_receive",
                    "title": "新闻女王",
                    "tmdbid": 226197,
                    "season": 2,
                    "preview_episode_count": 25,
                    "candidate_score": 60,
                }
            ],
        }
        later_blocked_preview = {
            "mode": "readonly-batch-mv3-share-preview",
            "items": [
                {
                    "status": "preview_blocked",
                    "title": "新闻女王",
                    "tmdbid": 226197,
                    "season": 2,
                    "preview_episode_count": 25,
                    "candidate_score": 60,
                    "preview_blockers": ["preview_size_delta_too_large"],
                }
            ],
        }

        review = build_batch_review_report(
            batch_plan,
            share_preview_reports=[stale_ready_preview, later_blocked_preview],
        )

        self.assertEqual(review["decision_counts"], {"manual_review_preview_blocked": 1})
        item = review["items"][0]
        self.assertEqual(item["decision"], "manual_review_preview_blocked")
        self.assertEqual(item["preview_status"], "preview_blocked")
        self.assertIn("preview_size_delta_too_large", item["reason_summary"])
        self.assertIn("人工核对", item["next_action"])

    def test_preview_plan_keeps_stronger_prior_decision_when_later_review_is_ready_only(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_TRANSFER,
                    "title": "隐秘的角落",
                    "tmdbid": 104960,
                    "season": 1,
                    "expected_episode_count": 12,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 3,
                            "search_keyword": "隐秘的角落",
                            "title": "隐秘的角落.全12集.2020.2160P",
                            "score": 75,
                            "size_delta_ratio": 0.3134,
                            "blockers": [],
                        }
                    },
                }
            ],
        }
        blocked_review = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "manual_review_preview_blocked",
                    "title": "隐秘的角落",
                    "tmdbid": 104960,
                    "season": 1,
                    "best_candidate_title": "隐秘的角落.全12集.2020.2160P",
                    "best_candidate_score": 75,
                    "best_candidate_size_delta_ratio": 0.3134,
                }
            ],
        }
        later_limited_review = {
            "mode": "readonly-batch-human-review-report",
            "items": [
                {
                    "decision": "ready_for_share_preview",
                    "title": "隐秘的角落",
                    "tmdbid": 104960,
                    "season": 1,
                    "preview_status": "planned_preview",
                    "best_candidate_title": "隐秘的角落.全12集.2020.2160P",
                    "best_candidate_score": 75,
                    "best_candidate_size_delta_ratio": 0.3134,
                }
            ],
        }

        report = build_batch_share_preview_plan(
            batch_plan,
            env_file="/safe/.env",
            review_reports=[blocked_review, later_limited_review],
        )

        self.assertEqual(report["executable_preview_items"], 0)
        self.assertEqual(report["items"][0]["status"], "skipped_preview")
        self.assertEqual(report["items"][0]["review_decision"], "manual_review_preview_blocked")
        self.assertIn("review_decision_blocked:manual_review_preview_blocked", report["items"][0]["skip_reasons"])

    def test_execute_preview_calls_readonly_preview_func_and_writes_reports(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": MANUAL_REVIEW,
                    "title": "巅峰对决",
                    "tmdbid": 111,
                    "season": 1,
                    "expected_episode_count": 4,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 3,
                            "search_keyword": "巅峰对决",
                            "title": "巅峰对决 S01E04",
                            "score": 65,
                            "blockers": ["episode_coverage_unclear"],
                        }
                    },
                }
            ],
        }
        calls = []

        def fake_preview(base_url, token, keyword, **kwargs):
            calls.append((base_url, token, keyword, kwargs))
            return {
                "ok": True,
                "selection_index": 5,
                "episode_count": 4,
                "episodes": [1, 2, 3, 4],
                "blockers": [],
                "missing_expected": [],
                "unexpected_episodes": [],
            }

        with tempfile.TemporaryDirectory() as tmp:
            report = build_batch_share_preview_plan(
                batch_plan,
                execute_preview=True,
                base_url="http://mv3.example",
                token="token",
                preview_func=fake_preview,
                preview_output_dir=tmp,
            )
            written = list(Path(tmp).glob("share-preview-111-s01-*.json"))

        self.assertEqual(report["executed_preview_items"], 1)
        self.assertEqual(report["ready_for_receive_items"], 1)
        self.assertEqual(report["items"][0]["status"], "preview_ready_for_receive")
        self.assertEqual(report["items"][0]["preview_episode_count"], 4)
        self.assertEqual(report["items"][0]["selection_index"], 5)
        self.assertEqual(calls[0][2], "巅峰对决")
        self.assertEqual(calls[0][3]["selection_index"], 3)
        self.assertEqual(calls[0][3]["expected_resource_title"], "巅峰对决 S01E04")
        self.assertEqual(calls[0][3]["expected_episode_count"], 4)
        self.assertEqual(len(written), 1)

    def test_execute_preview_uses_candidate_channel_when_cli_channel_absent(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": AUTO_TRANSFER,
                    "title": "一饭封神",
                    "tmdbid": 296217,
                    "season": 1,
                    "expected_episode_count": 25,
                    "recommended_candidate": {
                        "title": "一饭封神 第1季 更新至第25集 4K",
                        "channel": "pansou",
                    },
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 7,
                            "search_keyword": "一饭封神",
                            "title": "一饭封神 第1季 更新至第25集 4K",
                            "score": 95,
                            "blockers": [],
                        }
                    },
                }
            ],
        }
        planned = build_batch_share_preview_plan(batch_plan, env_file="/safe/.env", buckets=[AUTO_TRANSFER])
        self.assertEqual(planned["items"][0]["channels"], ["pansou"])
        self.assertIn("--channel pansou", planned["items"][0]["command"])

        calls = []

        def fake_preview(base_url, token, keyword, **kwargs):
            calls.append(kwargs)
            return {
                "ok": True,
                "selection_index": 7,
                "episode_count": 25,
                "episodes": list(range(1, 26)),
                "blockers": [],
                "missing_expected": [],
                "unexpected_episodes": [],
            }

        executed = build_batch_share_preview_plan(
            batch_plan,
            env_file="/safe/.env",
            buckets=[AUTO_TRANSFER],
            execute_preview=True,
            base_url="http://mv3.example",
            token="token",
            preview_func=fake_preview,
        )

        self.assertEqual(executed["ready_for_receive_items"], 1)
        self.assertEqual(calls[0]["channels"], ["pansou"])

    def test_execute_preview_blocks_complete_share_when_browse_size_is_too_different(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": MANUAL_REVIEW,
                    "title": "新闻女王",
                    "tmdbid": 226197,
                    "season": 2,
                    "size_bytes": 30 * 1024**3,
                    "expected_episode_count": 25,
                    "expected_episodes": list(range(1, 26)),
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 1,
                            "search_keyword": "新闻女王",
                            "title": "新闻女王2 全25集 高码",
                            "score": 60,
                            "blockers": [],
                        }
                    },
                }
            ],
        }

        def fake_preview(*args, **kwargs):
            return {
                "mode": "readonly-mv3-share-preview",
                "ok": True,
                "expected_episode_count": 25,
                "expected_episodes": list(range(1, 26)),
                "video_file_count": 25,
                "episode_count": 25,
                "episodes": list(range(1, 26)),
                "missing_expected": [],
                "unexpected_episodes": [],
                "blockers": [],
                "browse": {
                    "ok": True,
                    "items": [
                        {
                            "index": episode,
                            "name": f"The.QUEEN.of.News.S02E{episode:02d}.mp4",
                            "kind": "file",
                            "media_kind": "video",
                            "episode": episode,
                            "size": "12.00 GiB",
                        }
                        for episode in range(1, 26)
                    ],
                },
            }

        preview = build_batch_share_preview_plan(
            batch_plan,
            env_file="/safe/.env",
            execute_preview=True,
            base_url="http://mv3.local",
            token="token",
            preview_func=fake_preview,
        )
        receive_plan = build_batch_share_receive_plan(preview, env_file="/safe/.env")

        item = preview["items"][0]
        self.assertEqual(item["status"], "preview_blocked")
        self.assertFalse(item["preview_ok"])
        self.assertIn("preview_size_delta_too_large", item["preview_blockers"])
        self.assertGreater(item["preview_report"]["preview_size_delta_ratio"], 0.35)
        self.assertEqual(receive_plan["approval_required_items"], 0)

    def test_execute_preview_auto_enters_single_nested_folder(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": MANUAL_REVIEW,
                    "title": "折腰",
                    "tmdbid": 246,
                    "season": 1,
                    "expected_episode_count": 2,
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 2,
                            "search_keyword": "折腰",
                            "title": "名称: 折腰 (2025) 4K",
                            "score": 65,
                            "blockers": ["episode_coverage_unclear"],
                        }
                    },
                }
            ],
        }
        calls = []

        def fake_preview(base_url, token, keyword, **kwargs):
            calls.append(kwargs)
            if not kwargs.get("browse_cid"):
                return {
                    "ok": False,
                    "episode_count": 0,
                    "blockers": ["episode_count_mismatch"],
                    "missing_expected": [1, 2],
                    "unexpected_episodes": [],
                    "browse": {
                        "ok": True,
                        "item_count": 1,
                        "items": [
                            {
                                "kind": "folder",
                                "name": "折腰 (2025)",
                                "file_id": "folder-1",
                            }
                        ],
                    },
                }
            if kwargs.get("browse_cid") == "folder-1":
                return {
                    "ok": False,
                    "episode_count": 0,
                    "blockers": ["episode_count_mismatch"],
                    "missing_expected": [1, 2],
                    "unexpected_episodes": [],
                    "browse": {
                        "ok": True,
                        "item_count": 3,
                        "items": [
                            {
                                "kind": "folder",
                                "media_kind": "folder",
                                "name": "Season 1",
                                "file_id": "season-1",
                            },
                            {
                                "kind": "file",
                                "media_kind": "metadata_sidecar",
                                "name": "poster.jpg",
                                "file_id": "poster",
                            },
                            {
                                "kind": "file",
                                "media_kind": "metadata_sidecar",
                                "name": "tvshow.nfo",
                                "file_id": "nfo",
                            },
                        ],
                    },
                }
            return {
                "ok": True,
                "episode_count": 2,
                "episodes": [1, 2],
                "blockers": [],
                "missing_expected": [],
                "unexpected_episodes": [],
                "browse_cid": kwargs.get("browse_cid"),
            }

        report = build_batch_share_preview_plan(
            batch_plan,
            execute_preview=True,
            base_url="http://mv3.example",
            token="token",
            preview_func=fake_preview,
        )

        item = report["items"][0]
        self.assertEqual(report["ready_for_receive_items"], 1)
        self.assertEqual(item["status"], "preview_ready_for_receive")
        self.assertEqual(item["nested_preview_cid"], "season-1")
        self.assertEqual(len(item["nested_previews"]), 2)
        self.assertEqual(item["root_preview_report"]["episode_count"], 0)
        self.assertEqual(calls[0].get("browse_cid"), "")
        self.assertEqual(calls[1].get("browse_cid"), "folder-1")
        self.assertEqual(calls[2].get("browse_cid"), "season-1")

    def test_execute_preview_auto_enters_matching_season_folder(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": MANUAL_REVIEW,
                    "title": "9号秘事",
                    "tmdbid": 61746,
                    "season": 3,
                    "expected_episode_count": 6,
                    "expected_episodes": [1, 2, 3, 4, 5, 6],
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 3,
                            "search_keyword": "9号秘事",
                            "title": "名称: 9号秘事",
                            "score": 45,
                            "blockers": ["episode_coverage_unclear"],
                        }
                    },
                }
            ],
        }
        calls = []

        def fake_preview(base_url, token, keyword, **kwargs):
            calls.append(kwargs)
            if not kwargs.get("browse_cid"):
                return {
                    "ok": False,
                    "episode_count": 0,
                    "blockers": ["episode_count_mismatch"],
                    "missing_expected": [1, 2, 3, 4, 5, 6],
                    "unexpected_episodes": [],
                    "browse": {
                        "ok": True,
                        "items": [
                            {"kind": "folder", "media_kind": "folder", "name": "Season 1", "file_id": "season-1", "index": 1},
                            {"kind": "folder", "media_kind": "folder", "name": "Season 2", "file_id": "season-2", "index": 2},
                            {"kind": "folder", "media_kind": "folder", "name": "Season 3", "file_id": "season-3", "index": 3},
                            {"kind": "folder", "media_kind": "folder", "name": "Season 4", "file_id": "season-4", "index": 4},
                            {"kind": "file", "media_kind": "metadata_sidecar", "name": "tvshow.nfo", "file_id": "nfo"},
                            {"kind": "file", "media_kind": "metadata_sidecar", "name": "poster.jpg", "file_id": "poster"},
                            {"kind": "file", "media_kind": "file", "name": "theme.mp3", "file_id": "theme"},
                        ],
                    },
                }
            self.assertEqual(kwargs.get("browse_cid"), "season-3")
            return {
                "ok": True,
                "episode_count": 6,
                "episodes": [1, 2, 3, 4, 5, 6],
                "blockers": [],
                "missing_expected": [],
                "unexpected_episodes": [],
                "browse_cid": kwargs.get("browse_cid"),
            }

        report = build_batch_share_preview_plan(
            batch_plan,
            execute_preview=True,
            base_url="http://mv3.example",
            token="token",
            min_candidate_score=45,
            preview_func=fake_preview,
        )

        item = report["items"][0]
        self.assertEqual(report["ready_for_receive_items"], 1)
        self.assertEqual(item["status"], "preview_ready_for_receive")
        self.assertEqual(item["nested_preview_cid"], "season-3")
        self.assertEqual(item["nested_preview_folder_name"], "Season 3")
        self.assertEqual(item["nested_previews"][0]["index"], "3")
        self.assertEqual(calls[0].get("browse_cid"), "")
        self.assertEqual(calls[1].get("browse_cid"), "season-3")

    def test_execute_preview_keeps_mixed_folder_and_video_blocked(self) -> None:
        batch_plan = {
            "mode": "readonly-batch-state-plan",
            "items": [
                {
                    "bucket": MANUAL_REVIEW,
                    "title": "9号秘事",
                    "tmdbid": 61746,
                    "season": 3,
                    "expected_episode_count": 6,
                    "expected_episodes": [1, 2, 3, 4, 5, 6],
                    "candidate_diagnostics": {
                        "best_candidate": {
                            "search_index": 3,
                            "search_keyword": "9号秘事",
                            "title": "名称: 9号秘事",
                            "score": 45,
                            "blockers": ["episode_coverage_unclear"],
                        }
                    },
                }
            ],
        }
        calls = []

        def fake_preview(base_url, token, keyword, **kwargs):
            calls.append(kwargs)
            return {
                "ok": False,
                "episode_count": 1,
                "blockers": ["episode_count_mismatch"],
                "missing_expected": [2, 3, 4, 5, 6],
                "unexpected_episodes": [],
                "browse": {
                    "ok": True,
                    "items": [
                        {"kind": "folder", "media_kind": "folder", "name": "Season 3", "file_id": "season-3", "index": 3},
                        {"kind": "file", "media_kind": "video", "name": "Inside.No.9.S01E01.mkv", "file_id": "video-1"},
                    ],
                },
            }

        report = build_batch_share_preview_plan(
            batch_plan,
            execute_preview=True,
            base_url="http://mv3.example",
            token="token",
            min_candidate_score=45,
            preview_func=fake_preview,
        )

        item = report["items"][0]
        self.assertEqual(report["blocked_preview_items"], 1)
        self.assertEqual(item["status"], "preview_blocked")
        self.assertFalse(item["nested_preview_attempted"])
        self.assertEqual(len(item["nested_previews"]), 0)
        self.assertEqual(calls[0].get("browse_cid"), "")
        self.assertEqual(len(calls), 1)

    def test_receive_plan_uses_verified_nested_folder_preview(self) -> None:
        preview_report = {
            "mode": "readonly-batch-mv3-share-preview",
            "items": [
                {
                    "status": "preview_ready_for_receive",
                    "title": "折腰",
                    "tmdbid": 296753,
                    "season": 1,
                    "keyword": "折腰",
                    "selection_index": 2,
                    "expected_episode_count": 36,
                    "expected_episode_min": 1,
                    "expected_episode_max": 36,
                    "expected_title_contains": "折腰",
                    "cloud_media_path": "/已整理/series/折腰 (2025) {tmdbid=296753}/Season 1",
                    "cloud_title_path": "/已整理/series/折腰 (2025) {tmdbid=296753}",
                    "required_target_prefix": "/已整理/series/折腰 (2025) {tmdbid=296753}",
                    "preview_report_path": "/reports/share-preview-zheyao.json",
                    "preview_report": {"selected": {"channel": "pansou"}},
                    "nested_previews": [
                        {"depth": 1, "cid": "series-folder", "index": "1", "folder_name": "折腰 (2025)", "ok": False},
                        {"depth": 2, "cid": "season-folder", "index": "1", "folder_name": "Season 1", "ok": True},
                    ],
                },
                {
                    "status": "preview_blocked",
                    "title": "一饭封神",
                    "tmdbid": 296217,
                    "season": 1,
                    "preview_blockers": ["episode_count_mismatch"],
                },
            ],
        }

        plan = build_batch_share_receive_plan(
            preview_report,
            env_file="/safe/.env",
            target_path="/未整理",
        )

        ready = plan["items"][0]
        skipped = plan["items"][1]
        self.assertEqual(plan["approval_required_items"], 1)
        self.assertEqual(ready["status"], "approval_required")
        self.assertEqual(ready["receive_mode"], "receive_selected_folder")
        self.assertEqual(ready["cloud_media_path"], "/已整理/series/折腰 (2025) {tmdbid=296753}/Season 1")
        self.assertEqual(ready["cloud_title_path"], "/已整理/series/折腰 (2025) {tmdbid=296753}")
        self.assertEqual(ready["required_target_prefix"], "/已整理/series/折腰 (2025) {tmdbid=296753}")
        self.assertEqual(ready["channels"], ["pansou"])
        self.assertEqual(ready["browse_cid"], "series-folder")
        self.assertEqual(ready["browse_index"], 1)
        self.assertEqual(ready["verified_folder_browse_report"], "/reports/share-preview-zheyao.json")
        self.assertEqual(ready["expected_staging_path"], "/未整理/Season 1")
        self.assertIn("--receive-selected-folder", ready["command"])
        self.assertIn("--channel pansou", ready["command"])
        self.assertIn("--browse-cid series-folder", ready["command"])
        self.assertIn("--verified-folder-browse-report /reports/share-preview-zheyao.json", ready["command"])
        self.assertNotIn("--approve-receive", ready["command"])
        self.assertIn("approval required", ready["command"])
        self.assertEqual(skipped["status"], "skipped_receive")
        self.assertIn("preview_not_ready_for_receive", skipped["skip_reasons"])

        rendered = render_batch_share_receive_plan(plan, "markdown")
        self.assertIn("Batch MV3 Share Receive Plan", rendered)
        self.assertIn("折腰", rendered)
