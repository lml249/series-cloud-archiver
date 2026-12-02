from __future__ import annotations

import io
import json
import os
import socket
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest.mock import patch

from series_cloud_archiver.batch_pipeline import BatchPipelineActions, run_batch_pipeline
from series_cloud_archiver.batch_preview import (
    build_batch_share_preview_plan,
    build_batch_share_receive_plan,
)
from series_cloud_archiver.batch_runner import build_batch_plan
from series_cloud_archiver.batch_transfer import BatchTransferActions, run_batch_transfer
from series_cloud_archiver.cleanup_verify import verify_strm_paths
from series_cloud_archiver.cli import _execute_mv3_offline_add_one, main
from series_cloud_archiver.cloud_check import cloud_check_from_scan_report
from series_cloud_archiver.config import ScanConfig, config_from_env
from series_cloud_archiver.emby_groups import sync_emby_groups
from series_cloud_archiver.hlink_cleanup import preview_cloud_hlink_cleanup
from series_cloud_archiver.movie_ingest import MovieIngestActions, run_mcu_movie_ingest
from series_cloud_archiver.mv3 import (
    DEFAULT_INSTANCE_PATHS,
    MV3Client,
    _cloud_path_from_strm_content,
    _mv3_delete_115,
    _protected_cloud_file_names_from_strm_root,
    _read_cloud_folder_status,
    _sanitize_cloud_path_for_report,
    _sanitize_json,
    audit_mv3_cloud_embedded_subtitles,
    cleanup_mv3_cloud_duplicate_videos,
    cleanup_mv3_cloud_media_sidecars,
    inspect_mv3_capabilities,
    inspect_mv3_instances,
    normalize_mv3_received_season_folder,
    preview_mv3_share,
    probe_mv3,
    receive_mv3_share,
    render_mv3_capabilities_report,
    render_mv3_probe_report,
    repair_mv3_wrong_root_direct_season_pair,
    search_mv3_cloud_files_for_transfer_plan,
    search_mv3_resources,
)
from series_cloud_archiver.qb_orphan_cleanup import preview_qb_orphan_torrent_cleanup
from series_cloud_archiver.redaction import redact_sensitive_text
from series_cloud_archiver.scanner import scan
from series_cloud_archiver.transfer_plan import plan_mv3_share_search_from_transfer_plan


class _FakeHTTPResponse:
    def __init__(self, payload: object, status: int = 200, content_type: str = "application/json") -> None:
        self.status = status
        self._content_type = content_type
        if isinstance(payload, (dict, list)):
            self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        elif isinstance(payload, bytes):
            self._body = payload
        else:
            self._body = str(payload).encode("utf-8")

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> bool:
        return False

    def read(self, _limit: int = -1) -> bytes:
        return self._body

    @property
    def headers(self) -> dict[str, str]:
        return {"Content-Type": self._content_type}


def _http_error(url: str, status: int, body: bytes, content_type: str = "application/json") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url,
        status,
        f"HTTP {status}",
        {"Content-Type": content_type},
        io.BytesIO(body),
    )


class MuvyoV4CompatTest(unittest.TestCase):
    # --- Module A: Config, atomic env group, auth_scheme forwarding ---

    def test_config_auth_scheme_validation_and_atomic_muvyo_group(self) -> None:
        with self.assertRaises(ValueError):
            ScanConfig(media_roots=[], mv3_auth_scheme="basic")

        with tempfile.TemporaryDirectory() as tmp:
            env_muvyo = Path(tmp) / "muvyo.env"
            env_muvyo.write_text(
                "\n".join(
                    [
                        "MUVYO_BASE_URL=http://muvyo.example:7811",
                        "MUVYO_API_TOKEN=example-muvyo-token",
                        "MUVYO_AUTH_SCHEME=bearer",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                cfg = config_from_env(str(env_muvyo), [])
            self.assertEqual(cfg.mv3_base_url, "http://muvyo.example:7811")
            self.assertEqual(cfg.mv3_token, "example-muvyo-token")
            self.assertEqual(cfg.mv3_auth_scheme, "bearer")

            # Mixing protection: if MV3_BASE_URL is set, never fall back to MUVYO_API_TOKEN or MUVYO_AUTH_SCHEME
            env_mixed = Path(tmp) / "mixed.env"
            env_mixed.write_text(
                "\n".join(
                    [
                        "MV3_BASE_URL=http://mv3.example:7811",
                        "MUVYO_API_TOKEN=example-muvyo-token",
                        "MUVYO_AUTH_SCHEME=bearer",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                cfg_mixed = config_from_env(str(env_mixed), [])
            self.assertEqual(cfg_mixed.mv3_base_url, "http://mv3.example:7811")
            self.assertEqual(cfg_mixed.mv3_token, "")
            self.assertEqual(cfg_mixed.mv3_auth_scheme, "x-api-key")

    def test_auth_scheme_bearer_forwarded_through_mv3_entrypoints(self) -> None:
        seen_headers: list[dict[str, str]] = []

        def fake_urlopen(request, timeout):
            seen_headers.append({k.lower(): v for k, v in request.header_items()})
            return _FakeHTTPResponse({"success": True, "data": {"items": [], "engines": ["pansou"]}})

        with patch("urllib.request.urlopen", fake_urlopen):
            search_mv3_resources(
                "http://muvyo.example",
                "example-bearer-token",
                "Demo",
                engines=["pansou"],
                auth_scheme="bearer",
            )
        self.assertEqual(len(seen_headers), 1)
        self.assertEqual(seen_headers[0].get("authorization"), "Bearer example-bearer-token")
        self.assertNotIn("x-api-key", seen_headers[0])

    # --- Module B: Probes & native v4 capability fallback ---

    def test_probe_mv3_detects_muvyo_v4_server_meta_and_renders_markdown(self) -> None:
        def fake_urlopen(request, timeout):
            if request.full_url.endswith("/api/v1/system/health"):
                return _FakeHTTPResponse({"status": "ok", "version": "4.2.3"})
            if request.full_url.endswith("/api/v1/system/info"):
                return _FakeHTTPResponse({"version": "4.2.3", "engine": "native Rust mv_server"})
            raise _http_error(request.full_url, 404, b'{"detail": "Not Found"}')

        with patch("urllib.request.urlopen", fake_urlopen):
            report = probe_mv3("http://muvyo.example", "example-token")

        self.assertTrue(report["reachable"])
        self.assertEqual(report["server_version"], "4.2.3")
        self.assertEqual(report["server_engine"], "native Rust mv_server")
        self.assertEqual(report["api_discovery_mode"], "native_v4")
        md = render_mv3_probe_report(report, "markdown")
        self.assertIn("4.2.3", md)
        self.assertIn("native Rust mv_server", md)
        self.assertIn("native_v4", md)

    def test_inspect_mv3_capabilities_falls_back_to_native_v4_and_preserves_401(self) -> None:
        def fake_urlopen(request, timeout):
            url = request.full_url
            if "/openapi.json" in url:
                raise _http_error(url, 404, b'{"detail": "Not Found"}')
            if url.endswith("/api/v1/system/health"):
                return _FakeHTTPResponse({"status": "ok", "version": "4.2.3"})
            if url.endswith("/api/v1/system/info"):
                return _FakeHTTPResponse({"version": "4.2.3", "engine": "native Rust mv_server"})
            if url.endswith("/api/v1/cloud-drive/instances"):
                return _FakeHTTPResponse({"data": [{"slug": "115-default"}]})
            if url.endswith("/api/v1/share-transfer/drives"):
                return _FakeHTTPResponse({"data": [{"key": "115"}, {"key": "baidupan"}]})
            if url.endswith("/api/v1/resource-search/search-modes"):
                return _FakeHTTPResponse({"data": [{"key": "pansou"}]})
            if url.endswith("/api/v1/strm/config"):
                raise _http_error(url, 401, b'{"detail": "Unauthorized"}')
            raise AssertionError(f"unexpected url: {url}")

        with patch("urllib.request.urlopen", fake_urlopen):
            report = inspect_mv3_capabilities("http://muvyo.example", "example-token")

        self.assertTrue(report["reachable"])
        self.assertEqual(report["discovery_mode"], "native_probe_fallback")
        self.assertEqual(report["server"], {"version": "4.2.3", "engine": "native Rust mv_server"})
        self.assertIn("openapi_unavailable_used_native_probe", report["warnings"])
        self.assertIn("native_probe_auth_failed:/api/v1/strm/config:status_401", report["warnings"])
        self.assertEqual(len(report["share_drives"]), 2)
        self.assertEqual(len(report["search_modes"]), 1)
        self.assertEqual(report["categories"]["transfer_or_write_post"], [])
        self.assertGreaterEqual(len(report["categories"]["readonly_get"]), 5)
        strm_probe = [p for p in report["native_probes"] if p["path"] == "/api/v1/strm/config"][0]
        self.assertEqual(strm_probe["status"], 401)
        self.assertTrue(strm_probe["auth_failed"])
        md = render_mv3_capabilities_report(report, "markdown")
        self.assertIn("native_probe_fallback", md)
        self.assertIn("native Rust mv_server", md)

    def test_inspect_mv3_instances_includes_v4_default_paths(self) -> None:
        self.assertIn("/api/v1/system/health", DEFAULT_INSTANCE_PATHS)
        self.assertIn("/api/v1/share-transfer/drives", DEFAULT_INSTANCE_PATHS)
        self.assertIn("/api/v1/resource-search/search-modes", DEFAULT_INSTANCE_PATHS)

        seen_paths: list[str] = []

        def fake_urlopen(request, timeout):
            seen_paths.append(urllib.parse.urlparse(request.full_url).path)
            return _FakeHTTPResponse({"data": []})

        with patch("urllib.request.urlopen", fake_urlopen):
            report = inspect_mv3_instances("http://muvyo.example", "example-token")
        self.assertTrue(report["reachable"])
        self.assertIn("/api/v1/share-transfer/drives", seen_paths)

    # --- Module C: Search engines/channels mutex, v4 parsing, drive_type & transfer_plan ---

    def test_channel_and_engine_mutually_exclusive_in_api_and_cli(self) -> None:
        with self.assertRaises(ValueError):
            search_mv3_resources("http://muvyo.example", "example-token", "Demo", channels=["a"], engines=["b"])
        with self.assertRaises(ValueError):
            preview_mv3_share("http://muvyo.example", "example-token", "Demo", channels=["a"], engines=["b"])
        with self.assertRaises(ValueError):
            receive_mv3_share("http://muvyo.example", "example-token", "Demo", channels=["a"], engines=["b"])
        buf = io.StringIO()
        with patch("sys.stderr", buf):
            with self.assertRaises(SystemExit) as ctx:
                main(
                    [
                        "mv3-resource-search",
                        "--env-file",
                        "/example-host/.env",
                        "--keyword",
                        "Demo",
                        "--channel",
                        "a",
                        "--engine",
                        "b",
                    ]
                )
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("search_channel_and_engine_mutually_exclusive", buf.getvalue())

    def test_legacy_channel_on_muvyo_v4_blocks_preview_and_receive_with_zero_writes(self) -> None:
        called_paths: list[str] = []

        def fake_urlopen(request, timeout):
            path = urllib.parse.urlparse(request.full_url).path
            called_paths.append(path)
            return _FakeHTTPResponse(
                {
                    "success": True,
                    "data": {
                        "engines": ["pansou"],
                        "engine_details": [{"key": "pansou", "label": "PanSou", "status": "ok", "count": 1}],
                        "items": [
                            {
                                "title": "Demo S01E01",
                                "drive_type": "115",
                                "share_link": "http://115.example/s/sw3abcd1234",
                                "share_code": "a1b2",
                            }
                        ],
                    },
                }
            )

        with patch("urllib.request.urlopen", fake_urlopen):
            preview = preview_mv3_share("http://muvyo.example", "example-token", "Demo", channels=["pansou"])
            receive = receive_mv3_share(
                "http://muvyo.example",
                "example-token",
                "Demo",
                channels=["pansou"],
                receive_all_files=True,
            )
        self.assertFalse(preview["ok"])
        self.assertIn("legacy_channels_ignored_on_muvyo_v4_use_engines", preview["blockers"])
        self.assertFalse(receive["ok"])
        self.assertIn("legacy_channels_ignored_on_muvyo_v4_use_engines", receive["warnings"])
        self.assertEqual(called_paths, ["/api/v1/resource-search/search", "/api/v1/resource-search/search"])

    def test_search_mv3_resources_v4_parses_fields_filters_drive_type_and_warns_legacy_channel(self) -> None:
        bodies: list[dict[str, object]] = []

        def fake_urlopen(request, timeout):
            bodies.append(json.loads(request.data.decode("utf-8")))
            return _FakeHTTPResponse(
                {
                    "success": True,
                    "data": {
                        "engines": ["pansou"],
                        "engine_details": [
                            {"key": "pansou", "label": "PanSou", "status": "ok", "count": 2, "secret_url": "http://secret.example"}
                        ],
                        "items": [
                            {
                                "title": "Demo S01 2160p",
                                "drive_type": "baidupan",
                                "source_label": "PanSou-BD",
                                "size_bytes": 12000000000,
                                "resolution": "2160p",
                                "video_codec": "HEVC",
                                "audio_codec": "AAC",
                                "hdr": "HDR10",
                                "needs_resolve": False,
                                "unlock_points": 0,
                                "owned": False,
                                "share_link": "http://pan.example/s/bd123",
                                "share_code": "1234",
                            },
                            {
                                "title": "Demo S01 1080p",
                                "pan_type": "115",
                                "source_label": "PanSou-115",
                                "size_bytes": 8000000000,
                                "needs_resolve": True,
                                "unlock_points": 5,
                                "owned": True,
                                "share_link": "http://115.example/s/sw3abcd1234",
                                "share_code": "ab12",
                            },
                        ],
                    },
                }
            )

        with patch("urllib.request.urlopen", fake_urlopen):
            report = search_mv3_resources(
                "http://muvyo.example",
                "example-token",
                "Demo",
                engines=["pansou"],
                drive_type="115",
            )

        self.assertEqual(bodies[0], {"keyword": "Demo", "engines": ["pansou"]})
        self.assertEqual(report["drive_type_counts"], {"baidupan": 1, "115": 1})
        self.assertEqual(report["result_count"], 1)
        self.assertEqual(report["total_result_count"], 2)
        item = report["items"][0]
        # Preserves original 1-based server index (2, not 1)
        self.assertEqual(item["index"], 2)
        self.assertEqual(item["drive_type"], "115")
        self.assertEqual(item["channel"], "PanSou-115")
        self.assertEqual(item["source_label"], "PanSou-115")
        self.assertEqual(item["size_bytes"], 8000000000)
        self.assertTrue(item["needs_resolve"])
        self.assertEqual(item["unlock_points"], 5)
        self.assertTrue(item["owned"])
        # Search summary receive_code_available must remain False when only share_code is present
        self.assertFalse(item["receive_code_available"])
        self.assertEqual(report["engine_details"], [{"key": "pansou", "label": "PanSou", "status": "ok", "count": 2}])

        # Legacy --channel on v4 response must warn
        with patch("urllib.request.urlopen", fake_urlopen):
            legacy_report = search_mv3_resources("http://muvyo.example", "example-token", "Demo", channels=["pansou"])
        self.assertEqual(bodies[1], {"keyword": "Demo", "channels": ["pansou"]})
        self.assertIn("legacy_channels_ignored_on_muvyo_v4_use_engines", legacy_report["warnings"])

    def test_search_mv3_resources_never_treats_engine_details_as_items_and_warns_empty_engines(self) -> None:
        def fake_urlopen(request, timeout):
            return _FakeHTTPResponse(
                {
                    "success": True,
                    "data": {
                        "engines": [],
                        "engine_details": [{"key": "pansou", "label": "PanSou", "status": "disabled", "count": 0}],
                    },
                }
            )

        with patch("urllib.request.urlopen", fake_urlopen):
            report = search_mv3_resources("http://muvyo.example", "example-token", "Demo")
        self.assertEqual(report["items"], [])
        self.assertIn("no_search_engines_enabled", report["warnings"])

    def test_transfer_plan_consumes_size_bytes_and_blocks_cross_drive_and_needs_resolve(self) -> None:
        transfer_plan = {
            "mode": "readonly-mv3-transfer-plan",
            "items": [
                {
                    "title": "Demo (2024) {tmdbid=1001}",
                    "tmdbid": 1001,
                    "season": 1,
                    "expected_count": 10,
                    "expected_episodes": list(range(1, 11)),
                    "size_bytes": 10_000_000_000,
                    "source_paths": ["/example-source/Demo"],
                }
            ],
        }
        search_reports = {
            "Demo (2024) {tmdbid=1001}": {
                "ok": True,
                "engines": ["pansou"],
                "drive_type": "115",
                "items": [
                    {
                        "index": 1,
                        "title": "Demo S01E01-E10",
                        "channel": "PanSou-BD",
                        "source_label": "PanSou-BD",
                        "drive_type": "baidupan",
                        "size": "",
                        "size_bytes": 10_000_000_000,
                        "share_code_available": True,
                    },
                    {
                        "index": 2,
                        "title": "Demo S01E01-E10",
                        "channel": "PanSou-115",
                        "source_label": "PanSou-115",
                        "drive_type": "115",
                        "size": "",
                        "size_bytes": 10_000_000_000,
                        "needs_resolve": True,
                        "share_code_available": False,
                    },
                    {
                        "index": 3,
                        "title": "Demo S01E01-E10",
                        "channel": "PanSou-115",
                        "source_label": "PanSou-115",
                        "drive_type": "115",
                        "size": "",
                        "size_bytes": 9_800_000_000,
                        "needs_resolve": False,
                        "share_code_available": True,
                    },
                ],
            }
        }
        plan = plan_mv3_share_search_from_transfer_plan(transfer_plan, search_reports, storage="115-default")
        item = plan["items"][0]
        self.assertEqual(item["recommended_candidate"]["search_index"], 3)
        self.assertEqual(item["recommended_candidate"]["size_bytes"], 9_800_000_000)
        by_index = {cand["search_index"]: cand for cand in item["candidates"]}
        self.assertIn("drive_type_mismatch", by_index[1]["blockers"])
        self.assertIn("selected_resource_requires_connector_resolve", by_index[2]["blockers"])

    def test_batch_replay_preserves_engines_drive_type_and_expected_resource_title(self) -> None:
        cloud_report = {
            "items": [
                {
                    "status": "cloud_strm_not_found",
                    "title": "Demo (2024) {tmdbid=1001}",
                    "tmdbid": 1001,
                    "season": 1,
                    "expected_count": 1,
                    "expected_episodes": [1],
                    "size_bytes": 1_000_000_000,
                    "source_paths": ["/example-source/Demo"],
                }
            ]
        }
        share_search_plan = {
            "items": [
                {
                    "title": "Demo (2024) {tmdbid=1001}",
                    "tmdbid": 1001,
                    "season": 1,
                    "engines": ["pansou"],
                    "channels": [],
                    "drive_type": "115",
                    "recommended_candidate": {
                        "search_index": 2,
                        "search_keyword": "Demo",
                        "title": "Demo S01E01 1080p",
                        "channel": "PanSou-Display-Label",
                        "source_label": "PanSou-Display-Label",
                        "drive_type": "115",
                        "engines": ["pansou"],
                        "search_channels": [],
                        "needs_resolve": False,
                        "score": 85,
                        "size": "1.0 GB",
                        "size_bytes": 1_000_000_000,
                        "size_delta_ratio": 0.0,
                        "reasons": ["title_contains"],
                        "blockers": [],
                    },
                    "candidates": [],
                }
            ]
        }
        batch_plan = build_batch_plan(
            cloud_report=cloud_report,
            share_search_plans=[share_search_plan],
            cloud_root="/已整理",
            mv3_strm_root="/strm",
        )
        best = batch_plan["items"][0]["candidate_diagnostics"]["best_candidate"]
        self.assertEqual(best["engines"], ["pansou"])
        self.assertEqual(best["drive_type"], "115")
        self.assertEqual(best["source_label"], "PanSou-Display-Label")

        preview_calls: list[dict[str, object]] = []

        def fake_preview(base_url, token, keyword, **kwargs):
            preview_calls.append({"keyword": keyword, **kwargs})
            return {
                "ok": True,
                "selection_index": 2,
                "engines": kwargs.get("engines", []),
                "drive_type": kwargs.get("drive_type", ""),
                "episode_count": 1,
                "episodes": [1],
                "missing_expected": [],
                "unexpected_episodes": [],
                "blockers": [],
                "selected": {"title": "Demo S01E01 1080p", "channel": "PanSou-Display-Label", "source_label": "PanSou-Display-Label", "drive_type": "115"},
                "browse": {"items": [{"name": "Demo.S01E01.mkv", "kind": "file", "media_kind": "video", "size": "1.0 GB"}]},
            }

        with tempfile.TemporaryDirectory() as tmp:
            preview_plan = build_batch_share_preview_plan(
                batch_plan,
                execute_preview=True,
                base_url="http://muvyo.example",
                token="example-token",
                auth_scheme="bearer",
                preview_output_dir=tmp,
                preview_func=fake_preview,
            )
            row = preview_plan["items"][0]
            self.assertEqual(row["engines"], ["pansou"])
            self.assertEqual(row["channels"], [])
            self.assertIn("--engine pansou", row["command"])
            self.assertNotIn("--channel", row["command"])
            self.assertEqual(preview_calls[0]["engines"], ["pansou"])
            self.assertEqual(preview_calls[0]["channels"], [])
            self.assertEqual(preview_calls[0]["drive_type"], "115")
            self.assertEqual(preview_calls[0]["auth_scheme"], "bearer")

            receive_plan = build_batch_share_receive_plan(preview_plan, target_path="/未整理", storage="115-default")
            recv_row = receive_plan["items"][0]
            self.assertEqual(recv_row["engines"], ["pansou"])
            self.assertEqual(recv_row["channels"], [])
            self.assertEqual(recv_row["expected_resource_title"], "Demo S01E01 1080p")
            self.assertIn("--engine pansou", recv_row["command"])
            self.assertNotIn("--channel", recv_row["command"])

            receive_calls: list[dict[str, object]] = []

            def fake_receive(base_url, token, keyword, **kwargs):
                receive_calls.append({"keyword": keyword, **kwargs})
                return {"ok": False, "warnings": ["stop_after_receive_capture"]}

            cfg = ScanConfig(
                media_roots=[],
                mv3_base_url="http://muvyo.example",
                mv3_token="example-token",
                mv3_auth_scheme="bearer",
            )
            run_batch_transfer(
                receive_plan,
                output_dir=tmp,
                config=cfg,
                approve_receive=True,
                actions=BatchTransferActions(
                    receive_share=fake_receive,
                    browse_cloud=lambda *a, **kw: {"ok": False, "items": [], "warnings": ["path_info_not_found"]},
                ),
            )
            self.assertEqual(len(receive_calls), 1)
            self.assertEqual(receive_calls[0]["expected_resource_title"], "Demo S01E01 1080p")
            self.assertEqual(receive_calls[0]["engines"], ["pansou"])
            self.assertEqual(receive_calls[0]["channels"], [])
            self.assertEqual(receive_calls[0]["drive_type"], "115")
            self.assertEqual(receive_calls[0]["auth_scheme"], "bearer")

    def test_pipeline_does_not_fallback_to_pansou_channel_when_engines_set(self) -> None:
        search_calls: list[dict[str, object]] = []

        def fake_search(base_url, token, keyword, channels=None, engines=None, drive_type="", timeout=60, auth_scheme="x-api-key"):
            search_calls.append({"keyword": keyword, "channels": channels, "engines": engines, "auth_scheme": auth_scheme})
            return {"ok": False, "error_type": "TimeoutError", "items": [], "result_count": 0}

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ScanConfig(
                media_roots=[],
                mv3_base_url="http://muvyo.example",
                mv3_token="example-token",
                mv3_auth_scheme="bearer",
            )
            cloud_report = {
                "items": [
                    {
                        "status": "cloud_strm_not_found",
                        "title": "Demo",
                        "tmdbid": 1001,
                        "season": 1,
                        "expected_count": 1,
                        "expected_episodes": [1],
                        "size_bytes": 1000,
                        "source_paths": ["/example-source/Demo"],
                    }
                ]
            }
            run_batch_pipeline(
                output_dir=tmp,
                run_id="engine-timeout-check",
                config=cfg,
                cloud_report=cloud_report,
                execute_share_search=True,
                share_search_engines=["pansou"],
                actions=BatchPipelineActions(share_search=fake_search),
            )
        self.assertEqual(len(search_calls), 1)
        self.assertEqual(search_calls[0]["engines"], ["pansou"])
        self.assertEqual(search_calls[0]["channels"], [])
        self.assertEqual(search_calls[0]["auth_scheme"], "bearer")

    # --- Module D: 115 receive_code inference, redaction, receive write gates ---

    def test_115_receive_code_inferred_from_4char_item_share_code_and_redacted(self) -> None:
        sent_bodies: list[tuple[str, dict[str, object]]] = []

        def fake_urlopen(request, timeout):
            path = urllib.parse.urlparse(request.full_url).path
            body = json.loads(request.data.decode("utf-8"))
            sent_bodies.append((path, body))
            if path == "/api/v1/resource-search/search":
                return _FakeHTTPResponse(
                    {
                        "success": True,
                        "data": {
                            "engines": ["pansou"],
                            "items": [
                                {
                                    "title": "Demo S01E01",
                                    "drive_type": "115",
                                    "share_link": "http://115.example/s/sw3abcd1234",
                                    "share_code": "a1b2",
                                }
                            ],
                        },
                    }
                )
            if path == "/api/v1/share-transfer/parse":
                return _FakeHTTPResponse(
                    {
                        "success": True,
                        "data": {"provider": "115", "share_code": "sw3abcd1234", "receive_code": ""},
                    }
                )
            if path == "/api/v1/share-transfer/browse":
                return _FakeHTTPResponse(
                    {
                        "success": True,
                        "data": {
                            "items": [
                                {"name": "Demo.S01E01.mkv", "fid": "fid-1", "is_dir": False, "size": 1000}
                            ]
                        },
                    }
                )
            if path == "/api/v1/share-transfer/receive":
                return _FakeHTTPResponse({"success": True, "data": {"received": 1}})
            raise AssertionError(f"unexpected path: {path}")

        with patch("urllib.request.urlopen", fake_urlopen):
            report = receive_mv3_share(
                "http://muvyo.example",
                "example-token",
                "Demo",
                engines=["pansou"],
                receive_all_files=True,
                target_path="/未整理",
                storage="115-default",
            )

        self.assertTrue(report["ok"])
        self.assertTrue(report["receive_code_available"])
        self.assertTrue(report["receive_code_inferred_from_item_share_code"])
        # parse must NOT receive inferred share_code as receive_code
        parse_body = dict(sent_bodies)[ "/api/v1/share-transfer/parse" ]
        self.assertNotIn("receive_code", parse_body)
        # browse and receive MUST receive inferred 4-char receive_code
        browse_body = dict(sent_bodies)["/api/v1/share-transfer/browse"]
        receive_body = dict(sent_bodies)["/api/v1/share-transfer/receive"]
        self.assertEqual(browse_body.get("receive_code"), "a1b2")
        self.assertEqual(receive_body.get("receive_code"), "a1b2")
        # Plaintext receive_code must never leak into report JSON
        rendered = json.dumps(report, ensure_ascii=False)
        self.assertNotIn("a1b2", rendered)

    def test_non_115_or_share_id_never_infers_receive_code_and_blocks_receive(self) -> None:
        sent_paths: list[str] = []

        def fake_urlopen(request, timeout):
            path = urllib.parse.urlparse(request.full_url).path
            sent_paths.append(path)
            if path == "/api/v1/resource-search/search":
                return _FakeHTTPResponse(
                    {
                        "success": True,
                        "data": {
                            "engines": ["pansou"],
                            "items": [
                                {
                                    "title": "Demo S01E01",
                                    "drive_type": "baidupan",
                                    "share_link": "http://pan.example/s/bd123",
                                    "share_code": "z9y8",
                                }
                            ],
                        },
                    }
                )
            raise AssertionError(f"should not call downstream path: {path}")

        with patch("urllib.request.urlopen", fake_urlopen):
            report = receive_mv3_share(
                "http://muvyo.example",
                "example-token",
                "Demo",
                engines=["pansou"],
                receive_all_files=True,
                storage="115-default",
            )
        self.assertFalse(report["ok"])
        self.assertIn("share_provider_storage_mismatch", report["warnings"])
        self.assertEqual(sent_paths, ["/api/v1/resource-search/search"])

        # Negative case: shareId="abcd" (not share_code key) must NOT be inferred
        sent_bodies2: list[tuple[str, dict[str, object]]] = []

        def fake_urlopen_share_id(request, timeout):
            path = urllib.parse.urlparse(request.full_url).path
            sent_bodies2.append((path, json.loads(request.data.decode("utf-8"))))
            if path == "/api/v1/resource-search/search":
                return _FakeHTTPResponse(
                    {
                        "success": True,
                        "data": {
                            "engines": ["pansou"],
                            "items": [
                                {
                                    "title": "Demo S01E01",
                                    "drive_type": "115",
                                    "share_link": "http://115.example/s/sw3abcd1234",
                                    "shareId": "abcd",
                                }
                            ],
                        },
                    }
                )
            if path == "/api/v1/share-transfer/parse":
                return _FakeHTTPResponse({"success": True, "data": {"provider": "115", "share_code": "sw3abcd1234", "receive_code": ""}})
            if path == "/api/v1/share-transfer/browse":
                return _FakeHTTPResponse({"success": False, "message": "receive code required"})
            raise AssertionError(f"receive must not be called when browse fails: {path}")

        with patch("urllib.request.urlopen", fake_urlopen_share_id):
            report2 = receive_mv3_share(
                "http://muvyo.example",
                "example-token",
                "Demo",
                engines=["pansou"],
                receive_all_files=True,
                storage="115-default",
            )
        self.assertFalse(report2["ok"])
        self.assertFalse(report2["receive_code_inferred_from_item_share_code"])
        self.assertNotIn("receive_code", dict(sent_bodies2)["/api/v1/share-transfer/browse"])
        self.assertNotIn("/api/v1/share-transfer/receive", [p for p, _ in sent_bodies2])

    def test_sensitive_key_redaction_covers_pwd_and_share_id(self) -> None:
        redacted = _sanitize_json({"pwd": "x9y8", "shareId": "abc123", "share_id": "def456", "title": "Demo"})
        self.assertEqual(redacted["pwd"], "[REDACTED]")
        self.assertEqual(redacted["shareId"], "[REDACTED]")
        self.assertEqual(redacted["share_id"], "[REDACTED]")
        self.assertEqual(redacted["title"], "Demo")

    # --- Module E: strm-url subtitle audit, folder browse guard, path sanitization, multi-drive STRM ---

    def test_audit_cloud_subtitles_prefers_strm_url_and_blocks_auth_or_non115_fallback(self) -> None:
        probed_targets: list[str] = []

        def fake_probe(_tool, target, _timeout):
            probed_targets.append(target)
            return {
                "ok": True,
                "subtitle_streams": [{"index": 2, "codec_type": "subtitle", "codec_name": "subrip", "language": "zho", "title": "中文"}],
            }

        def fake_urlopen_v4(request, timeout):
            url = request.full_url
            if "/api/v1/files/cloud/info?" in url:
                return _FakeHTTPResponse({"success": True, "data": {"file_id": "f-1", "is_dir": True}})
            if "/api/v1/files/cloud/browse?" in url:
                return _FakeHTTPResponse(
                    {"success": True, "data": {"items": [{"name": "Demo.S01E01.mkv", "fid": "v-1", "is_dir": False, "pc": "example-pickcode"}]}}
                )
            if "/api/v1/files/cloud/strm-url?" in url:
                return _FakeHTTPResponse({"success": True, "data": {"url": "http://muvyo.example/redirect?path=%2FDemo.S01E01.mkv&storage=baidupan-default&sign=example-sign"}})
            raise AssertionError(f"unexpected url: {url}")

        with patch("urllib.request.urlopen", fake_urlopen_v4):
            report = audit_mv3_cloud_embedded_subtitles(
                "http://muvyo.example",
                "example-token",
                path="/未整理/Demo",
                storage="baidupan-default",
                expected_episode_count=1,
                probe_runner=fake_probe,
            )
        self.assertTrue(report["ok"])
        self.assertEqual(report["summary"]["strm_url_resolved_count"], 1)
        self.assertEqual(report["summary"]["redirect_fallback_count"], 0)
        self.assertNotIn("example-sign", json.dumps(report, ensure_ascii=False))
        self.assertIn("storage=baidupan-default", probed_targets[0])

        # 401 auth failure must NOT fall back to /redirect and must block
        def fake_urlopen_401(request, timeout):
            url = request.full_url
            if "/api/v1/files/cloud/info?" in url:
                return _FakeHTTPResponse({"success": True, "data": {"file_id": "f-1", "is_dir": True}})
            if "/api/v1/files/cloud/browse?" in url:
                return _FakeHTTPResponse(
                    {"success": True, "data": {"items": [{"name": "Demo.S01E01.mkv", "fid": "v-1", "is_dir": False, "pc": "example-pickcode"}]}}
                )
            if "/api/v1/files/cloud/strm-url?" in url:
                raise _http_error(url, 401, b'{"detail": "Unauthorized"}')
            raise AssertionError(f"unexpected url: {url}")

        with patch("urllib.request.urlopen", fake_urlopen_401):
            report_401 = audit_mv3_cloud_embedded_subtitles(
                "http://muvyo.example",
                "example-token",
                path="/未整理/Demo",
                storage="115-default",
                expected_episode_count=1,
                probe_runner=fake_probe,
            )
        self.assertFalse(report_401["ok"])
        self.assertIn("strm_url_auth_failed", report_401["blockers"])
        self.assertEqual(report_401["summary"]["redirect_fallback_count"], 0)

        # Non-115 storage when strm-url route is 404 must NOT fall back to 115 /redirect
        def fake_urlopen_non115_404(request, timeout):
            url = request.full_url
            if "/api/v1/files/cloud/info?" in url:
                return _FakeHTTPResponse({"success": True, "data": {"file_id": "f-1", "is_dir": True}})
            if "/api/v1/files/cloud/browse?" in url:
                return _FakeHTTPResponse(
                    {"success": True, "data": {"items": [{"name": "Demo.S01E01.mkv", "fid": "v-1", "is_dir": False, "pc": "example-pickcode"}]}}
                )
            if "/api/v1/files/cloud/strm-url?" in url:
                raise _http_error(url, 404, b'{"detail": "Not Found"}')
            raise AssertionError(f"unexpected url: {url}")

        with patch("urllib.request.urlopen", fake_urlopen_non115_404):
            report_non115 = audit_mv3_cloud_embedded_subtitles(
                "http://muvyo.example",
                "example-token",
                path="/未整理/Demo",
                storage="baidupan-default",
                expected_episode_count=1,
                probe_runner=fake_probe,
            )
        self.assertFalse(report_non115["ok"])
        self.assertIn("strm_url_probe_target_unavailable", report_non115["blockers"])
        self.assertEqual(report_non115["summary"]["redirect_fallback_count"], 0)

        # File-level 404 or timeout must NOT fall back to /redirect and must block
        def fake_urlopen_file_404(request, timeout):
            url = request.full_url
            if "/api/v1/files/cloud/info?" in url:
                return _FakeHTTPResponse({"success": True, "data": {"file_id": "f-1", "is_dir": True}})
            if "/api/v1/files/cloud/browse?" in url:
                return _FakeHTTPResponse(
                    {"success": True, "data": {"items": [{"name": "Demo.S01E01.mkv", "fid": "v-1", "is_dir": False, "pc": "example-pickcode"}]}}
                )
            if "/api/v1/files/cloud/strm-url?" in url:
                raise _http_error(url, 404, b'{"message": "file not found"}')
            raise AssertionError(f"unexpected url: {url}")

        with patch("urllib.request.urlopen", fake_urlopen_file_404):
            report_file_404 = audit_mv3_cloud_embedded_subtitles(
                "http://muvyo.example",
                "example-token",
                path="/未整理/Demo",
                storage="115-default",
                expected_episode_count=1,
                probe_runner=fake_probe,
            )
        self.assertFalse(report_file_404["ok"])
        self.assertIn("strm_url_lookup_failed", report_file_404["blockers"])
        self.assertEqual(report_file_404["summary"]["redirect_fallback_count"], 0)

        def fake_urlopen_timeout(request, timeout):
            url = request.full_url
            if "/api/v1/files/cloud/info?" in url:
                return _FakeHTTPResponse({"success": True, "data": {"file_id": "f-1", "is_dir": True}})
            if "/api/v1/files/cloud/browse?" in url:
                return _FakeHTTPResponse(
                    {"success": True, "data": {"items": [{"name": "Demo.S01E01.mkv", "fid": "v-1", "is_dir": False, "pc": "example-pickcode"}]}}
                )
            if "/api/v1/files/cloud/strm-url?" in url:
                raise socket.timeout("timed out")
            raise AssertionError(f"unexpected url: {url}")

        with patch("urllib.request.urlopen", fake_urlopen_timeout):
            report_timeout = audit_mv3_cloud_embedded_subtitles(
                "http://muvyo.example",
                "example-token",
                path="/未整理/Demo",
                storage="115-default",
                expected_episode_count=1,
                probe_runner=fake_probe,
            )
        self.assertFalse(report_timeout["ok"])
        self.assertIn("strm_url_probe_failed", report_timeout["blockers"])
        self.assertEqual(report_timeout["summary"]["redirect_fallback_count"], 0)

    def test_read_cloud_folder_status_blocks_115_fallback_for_non_115_storage(self) -> None:
        seen_paths: list[str] = []

        def fake_urlopen(request, timeout):
            path = urllib.parse.urlparse(request.full_url).path
            seen_paths.append(path)
            raise _http_error(request.full_url, 500, b'{"detail": "error"}')

        client = MV3Client("http://muvyo.example", "example-token")
        with patch("urllib.request.urlopen", fake_urlopen):
            _read_cloud_folder_status(client, "cid-1", "baidupan-default", 100)
        self.assertEqual(seen_paths, ["/api/v1/files/cloud/browse"])

        seen_paths.clear()
        with patch("urllib.request.urlopen", fake_urlopen):
            _read_cloud_folder_status(client, "cid-1", "115-default", 100)
        self.assertEqual(seen_paths, ["/api/v1/files/cloud/browse", "/api/v1/files/115/browse"])

    def test_sanitize_cloud_path_and_multidrive_strm_consistency(self) -> None:
        raw_url = (
            "http://muvyo.example/redirect?"
            "path=%2F%E5%B7%B2%E6%95%B4%E7%90%86%2Fseries%2FDemo%20%282024%29%20%7Btmdbid%3D1001%7D%2FSeason%201%2FDemo.S01E01.mkv"
            "&storage=baidupan-default&pickcode=example-pickcode&sign=example-sign"
        )
        self.assertEqual(
            _sanitize_cloud_path_for_report(raw_url),
            "/已整理/series/Demo (2024) {tmdbid=1001}/Season 1/Demo.S01E01.mkv",
        )
        self.assertEqual(
            _sanitize_cloud_path_for_report("/已整理/Demo/S01E01.mkv?storage=115-default&token=example-token"),
            "/已整理/Demo/S01E01.mkv",
        )
        self.assertEqual(
            _cloud_path_from_strm_content(raw_url),
            "/已整理/series/Demo (2024) {tmdbid=1001}/Season 1/Demo.S01E01.mkv",
        )

        with tempfile.TemporaryDirectory() as tmp:
            strm_root = Path(tmp) / "cloud-strm" / "series"
            season_dir = strm_root / "Demo (2024) {tmdbid=1001}" / "Season 1"
            season_dir.mkdir(parents=True)
            (season_dir / "Demo - S01E01.strm").write_text(raw_url + "\n", encoding="utf-8")

            verify_report = verify_strm_paths(
                "Demo (2024) {tmdbid=1001}",
                [str(strm_root)],
                expected_episode_count=1,
                expected_episode_min=1,
                expected_episode_max=1,
                required_target_prefix="/已整理/series",
            )
            self.assertTrue(verify_report["ok"])

            scan_report = {
                "candidates": [
                    {
                        "title": "Demo (2024) {tmdbid=1001}",
                        "path": "/example-source/Demo (2024)",
                        "status": "candidate_for_cloud_check",
                        "size_bytes": 1000,
                        "video_count": 1,
                        "seasons": [1],
                        "episodes_by_season": {"1": [1]},
                        "mp": {"tmdbid": 1001, "season": 1},
                    }
                ]
            }
            cloud_report = cloud_check_from_scan_report(scan_report, [str(strm_root)])
            self.assertEqual(cloud_report.items[0].status, "cloud_strm_complete")

    # --- Module F: _mv3_delete_115 delete_strm parameter & MCU movie ingest forwarding ---

    def test_mv3_delete_115_optional_delete_strm_flag(self) -> None:
        sent: list[dict[str, object]] = []

        def fake_urlopen(request, timeout):
            sent.append(json.loads(request.data.decode("utf-8")))
            return _FakeHTTPResponse({"success": True, "data": {"deleted": 1}})

        client = MV3Client("http://muvyo.example", "example-token")
        with patch("urllib.request.urlopen", fake_urlopen):
            res_default = _mv3_delete_115(client, ["fid-1"], "115-default")
            res_explicit = _mv3_delete_115(client, ["fid-1"], "115-default", delete_strm=False)

        self.assertNotIn("delete_strm", sent[0])
        self.assertEqual(sent[1].get("delete_strm"), False)
        self.assertEqual(res_explicit["request_summary"].get("delete_strm"), False)
        self.assertTrue(res_default["ok"])
        self.assertTrue(res_explicit["ok"])

    def test_mcu_movie_ingest_blocks_channel_engine_mutex_and_forwards_auth_scheme(self) -> None:
        plan = {"movie": {"order": 1, "tmdb_id": 1726}, "search_keywords": ["Iron Man"]}
        blocked = run_mcu_movie_ingest(
            plan,
            mv3_base_url="http://muvyo.example",
            mv3_token="example-token",
            channels=["a"],
            engines=["b"],
        )
        self.assertFalse(blocked["ok"])
        self.assertIn("search_channel_and_engine_mutually_exclusive", blocked["blockers"])

        captured: list[dict[str, object]] = []

        def fake_preview(**kwargs):
            captured.append(kwargs)
            return {"ok": False}

        run_mcu_movie_ingest(
            plan,
            mv3_base_url="http://muvyo.example",
            mv3_token="example-token",
            mv3_auth_scheme="bearer",
            engines=["pansou"],
            drive_type="115",
            actions=MovieIngestActions(
                preview_share=fake_preview,
                receive_share=lambda **kw: {"ok": False},
                browse_cloud=lambda **kw: {"ok": False},
                audit_subtitles=lambda **kw: {"ok": False},
                organize_movie=lambda **kw: {"ok": False},
            ),
        )
        self.assertEqual(captured[0]["auth_scheme"], "bearer")
        self.assertEqual(captured[0]["engines"], ["pansou"])
        self.assertEqual(captured[0]["drive_type"], "115")

    # --- T05 Review Fix Regression Tests (Findings 1-8) ---

    def test_drive_type_cannot_override_known_storage_drive_type_and_blocks_cross_drive_receive(self) -> None:
        called_paths: list[str] = []

        def fake_urlopen(request, timeout):
            path = urllib.parse.urlparse(request.full_url).path
            called_paths.append(path)
            if path == "/api/v1/resource-search/search":
                return _FakeHTTPResponse(
                    {
                        "success": True,
                        "data": {
                            "engines": ["pansou"],
                            "items": [
                                {
                                    "title": "Demo S01E01",
                                    "drive_type": "baidupan",
                                    "share_link": "http://pan.example/s/bd123",
                                }
                            ],
                        },
                    }
                )
            raise AssertionError(f"downstream path must not be called: {path}")

        with patch("urllib.request.urlopen", fake_urlopen):
            report = receive_mv3_share(
                "http://muvyo.example",
                "example-token",
                "Demo",
                engines=["pansou"],
                drive_type="baidupan",
                storage="115-default",
                receive_all_files=True,
            )
        self.assertFalse(report["ok"])
        self.assertIn("share_drive_type_storage_mismatch", report["warnings"])
        self.assertEqual(called_paths, ["/api/v1/resource-search/search"])

        # Parse provider conflict when search item had no drive_type
        called_paths2: list[str] = []

        def fake_urlopen_parse_conflict(request, timeout):
            path = urllib.parse.urlparse(request.full_url).path
            called_paths2.append(path)
            if path == "/api/v1/resource-search/search":
                return _FakeHTTPResponse(
                    {
                        "success": True,
                        "data": {
                            "engines": ["pansou"],
                            "items": [{"title": "Demo S01E01", "share_link": "http://pan.example/s/bd123"}],
                        },
                    }
                )
            if path == "/api/v1/share-transfer/parse":
                return _FakeHTTPResponse(
                    {"success": True, "data": {"provider": "baidupan", "share_code": "bd123", "receive_code": ""}}
                )
            raise AssertionError(f"browse/receive must not be called on provider conflict: {path}")

        with patch("urllib.request.urlopen", fake_urlopen_parse_conflict):
            report2 = receive_mv3_share(
                "http://muvyo.example",
                "example-token",
                "Demo",
                engines=["pansou"],
                storage="115-default",
                receive_all_files=True,
            )
        self.assertFalse(report2["ok"])
        self.assertIn("share_provider_storage_mismatch", report2["warnings"])
        self.assertEqual(called_paths2, ["/api/v1/resource-search/search", "/api/v1/share-transfer/parse"])

    def test_ambiguous_duplicate_expected_resource_title_blocks_even_when_index_matches(self) -> None:
        called_paths: list[str] = []

        def fake_urlopen(request, timeout):
            path = urllib.parse.urlparse(request.full_url).path
            called_paths.append(path)
            return _FakeHTTPResponse(
                {
                    "success": True,
                    "data": {
                        "engines": ["pansou"],
                        "items": [
                            {"title": "Duplicate Share", "drive_type": "115", "share_link": "http://115.example/s/sw3aaa"},
                            {"title": "Duplicate Share", "drive_type": "115", "share_link": "http://115.example/s/sw3bbb"},
                        ],
                    },
                }
            )

        with patch("urllib.request.urlopen", fake_urlopen):
            preview = preview_mv3_share(
                "http://muvyo.example",
                "example-token",
                "Duplicate",
                selection_index=1,
                expected_resource_title="Duplicate Share",
                engines=["pansou"],
            )
            receive = receive_mv3_share(
                "http://muvyo.example",
                "example-token",
                "Duplicate",
                selection_index=1,
                expected_resource_title="Duplicate Share",
                engines=["pansou"],
                receive_all_files=True,
            )
        self.assertFalse(preview["ok"])
        self.assertIn("ambiguous_expected_resource_title", preview["blockers"])
        self.assertFalse(receive["ok"])
        self.assertIn("ambiguous_expected_resource_title", receive["warnings"])
        self.assertEqual(called_paths, ["/api/v1/resource-search/search", "/api/v1/resource-search/search"])

    def test_mcu_movie_ingest_binds_preview_selected_title_or_blocks_when_missing(self) -> None:
        plan = {"movie": {"order": 1, "tmdb_id": 1726}, "search_keywords": ["Iron Man"]}
        received_kwargs: list[dict[str, object]] = []

        def fake_preview_with_title(**kwargs):
            return {
                "ok": True,
                "selection_index": 2,
                "selected": {"title": "Iron Man 2008 4K HDR"},
                "browse": {
                    "items": [
                        {
                            "index": 1,
                            "name": "Iron.Man.2008.2160p.BluRay.x265.mkv",
                            "kind": "file",
                            "media_kind": "video",
                            "size": "25 GB",
                        }
                    ]
                },
            }

        def fake_receive(**kwargs):
            received_kwargs.append(kwargs)
            return {"ok": False}

        run_mcu_movie_ingest(
            plan,
            mv3_base_url="http://muvyo.example",
            mv3_token="example-token",
            approve_receive=True,
            actions=MovieIngestActions(
                preview_share=fake_preview_with_title,
                receive_share=fake_receive,
                browse_cloud=lambda **kw: {"ok": False},
                audit_subtitles=lambda **kw: {"ok": False},
                organize_movie=lambda **kw: {"ok": False},
            ),
        )
        self.assertEqual(len(received_kwargs), 1)
        self.assertEqual(received_kwargs[0]["expected_resource_title"], "Iron Man 2008 4K HDR")
        self.assertEqual(received_kwargs[0]["selection_index"], 2)

        # Missing selected title in preview must block receive with zero calls
        received_kwargs.clear()
        blocked = run_mcu_movie_ingest(
            plan,
            mv3_base_url="http://muvyo.example",
            mv3_token="example-token",
            approve_receive=True,
            actions=MovieIngestActions(
                preview_share=lambda **kw: {
                    "ok": True,
                    "selected": {},
                    "browse": {
                        "items": [
                            {
                                "index": 1,
                                "name": "Iron.Man.2008.2160p.BluRay.x265.mkv",
                                "kind": "file",
                                "media_kind": "video",
                                "size": "25 GB",
                            }
                        ]
                    },
                },
                receive_share=fake_receive,
                browse_cloud=lambda **kw: {"ok": False},
                audit_subtitles=lambda **kw: {"ok": False},
                organize_movie=lambda **kw: {"ok": False},
            ),
        )
        self.assertFalse(blocked["ok"])
        self.assertIn("preview_selected_resource_title_missing", blocked["blockers"])
        self.assertEqual(received_kwargs, [])

    def test_strm_absolute_path_with_query_params_stripped_in_duplicate_cleanup_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            strm_root = Path(tmp) / "cloud-strm"
            season_dir = strm_root / "Demo (2024) {tmdbid=1001}" / "Season 1"
            season_dir.mkdir(parents=True)
            dirty_target = (
                "/example-wrong/Demo (2024)/Season 1/Demo.S01E01.mkv"
                "?storage=115-default&sign=sig999&pwd=abcd&auth=tok1&pickcode=pc123456"
            )
            (season_dir / "Demo - S01E01.strm").write_text(dirty_target + "\n", encoding="utf-8")

            protected = _protected_cloud_file_names_from_strm_root(str(season_dir), "/已整理/series")
            self.assertEqual(protected["names"], ["Demo.S01E01.mkv"])
            self.assertEqual(protected["records"][0]["target_name"], "Demo.S01E01.mkv")
            self.assertEqual(protected["records"][0]["target_path"], "/example-wrong/Demo (2024)/Season 1/Demo.S01E01.mkv")
            protected_json = json.dumps(protected, ensure_ascii=False)
            for forbidden_token in ("storage=", "sign=", "sig999", "pwd=", "abcd", "auth=", "tok1", "pickcode=", "pc123456"):
                self.assertNotIn(forbidden_token, protected_json)

            verify_report = verify_strm_paths(
                "Demo (2024) {tmdbid=1001}",
                [str(strm_root)],
                expected_episode_count=1,
                expected_episode_min=1,
                expected_episode_max=1,
                required_target_prefix="/已整理/series",
                forbidden_target_prefixes=["/example-wrong"],
            )
            self.assertFalse(verify_report["ok"])
            mismatch_sample = verify_report["strm"]["roots"][0]["target_prefix_mismatch_samples"][0]
            forbidden_sample = verify_report["strm"]["roots"][0]["forbidden_target_samples"][0]
            self.assertEqual(mismatch_sample["target"], "/example-wrong/Demo (2024)/Season 1/Demo.S01E01.mkv")
            self.assertEqual(mismatch_sample["resolved_target"], "/example-wrong/Demo (2024)/Season 1/Demo.S01E01.mkv")
            self.assertEqual(forbidden_sample["target"], "/example-wrong/Demo (2024)/Season 1/Demo.S01E01.mkv")
            self.assertEqual(forbidden_sample["resolved_target"], "/example-wrong/Demo (2024)/Season 1/Demo.S01E01.mkv")
            verify_json = json.dumps(verify_report, ensure_ascii=False)
            for forbidden_token in ("storage=", "sign=", "sig999", "pwd=", "abcd", "auth=", "tok1", "pickcode=", "pc123456"):
                self.assertNotIn(forbidden_token, verify_json)

            # Nested query inside URL path param is also stripped
            nested_url = (
                "http://muvyo.example/redirect?"
                "path=%2Fexample%2FDemo.S01E01.mkv%3Fsign%3Dsig999%26pwd%3Dabcd&storage=115-default"
            )
            self.assertEqual(_sanitize_cloud_path_for_report(nested_url), "/example/Demo.S01E01.mkv")

            # redaction.py redacts sign/pwd/auth/share_id/shareId
            redacted = redact_sensitive_text(
                "http://muvyo.example/x?sign=sig999&pwd=abcd&auth=tok1&share_id=sid1&shareId=sid2"
            )
            for secret in ("sig999", "abcd", "tok1", "sid1", "sid2"):
                self.assertNotIn(secret, redacted)

    def test_bearer_auth_scheme_forwarded_through_normalize_and_direct_season_pair_repair(self) -> None:
        seen: list[tuple[str, dict[str, str]]] = []
        state = {"moved": False, "created": False}

        def fake_urlopen_normalize(request, timeout):
            path = urllib.parse.urlparse(request.full_url).path
            query = urllib.parse.parse_qs(urllib.parse.urlparse(request.full_url).query)
            seen.append((path, {k.lower(): v for k, v in request.header_items()}))
            if path == "/api/v1/files/cloud/info":
                req_path = query.get("path", [""])[0]
                if req_path == "/未整理/Season 01" and not state["moved"]:
                    return _FakeHTTPResponse({"success": True, "data": {"file_id": "src-1", "is_dir": True}})
                if req_path == "/未整理/Demo (2024) {tmdbid=1001}/Season 01" and state["moved"]:
                    return _FakeHTTPResponse({"success": True, "data": {"file_id": "src-1", "is_dir": True}})
                return _FakeHTTPResponse({"success": False, "message": "not found"})
            if path == "/api/v1/files/cloud/browse":
                return _FakeHTTPResponse(
                    {"success": True, "data": {"items": [{"name": "Demo.S01E01.mkv", "fid": "v-1", "is_dir": False, "s": 100}]}}
                )
            if path == "/api/v1/files/115/browse":
                cid = query.get("cid", ["0"])[0]
                if cid == "0":
                    return _FakeHTTPResponse({"success": True, "data": {"items": [{"n": "未整理", "cid": "unorg-1", "is_dir": True}]}})
                return _FakeHTTPResponse({"success": True, "data": {"items": []}})
            if path == "/api/v1/files/115/folder":
                state["created"] = True
                return _FakeHTTPResponse({"success": True, "data": {"cid": "title-dir-1"}})
            if path == "/api/v1/files/115/move":
                state["moved"] = True
                return _FakeHTTPResponse({"success": True, "data": {}})
            raise AssertionError(f"unexpected path: {path}")

        with patch("urllib.request.urlopen", fake_urlopen_normalize):
            norm_report = normalize_mv3_received_season_folder(
                "http://muvyo.example",
                "example-bearer-token",
                source_path="/未整理/Season 01",
                title="Demo",
                tmdb_id=1001,
                season=1,
                year=2024,
                approve_move=True,
                auth_scheme="bearer",
            )
        self.assertTrue(norm_report["ok"])
        paths_seen = [p for p, _ in seen]
        self.assertIn("/api/v1/files/115/browse", paths_seen)
        self.assertIn("/api/v1/files/115/folder", paths_seen)
        for _path, headers in seen:
            self.assertEqual(headers.get("authorization"), "Bearer example-bearer-token")
            self.assertNotIn("x-api-key", headers)

        # Direct season pair repair also forwards bearer into ensure_mv3_115_path
        seen.clear()
        repair_state = {"moved": False, "created": False}
        with tempfile.TemporaryDirectory() as tmp:
            strm_season = Path(tmp) / "cloud-strm" / "series" / "Demo (2024) {tmdbid=1001}" / "Season 01"
            strm_season.mkdir(parents=True)
            (strm_season / "Demo - S01E01.strm").write_text(
                "http://muvyo.example/redirect?path=%2F%E5%B7%B2%E6%95%B4%E7%90%86%2Fseries%2Fseries%2FDemo%20%282024%29%20%7Btmdbid%3D1001%7D%2FS01%2FDemo.S01E01.mkv\n",
                encoding="utf-8",
            )

            def fake_urlopen_repair(request, timeout):
                path = urllib.parse.urlparse(request.full_url).path
                query = urllib.parse.parse_qs(urllib.parse.urlparse(request.full_url).query)
                seen.append((path, {k.lower(): v for k, v in request.header_items()}))
                wrong_s = "/已整理/series/series/Demo (2024) {tmdbid=1001}/S01"
                correct_s = "/已整理/series/Demo (2024) {tmdbid=1001}/Season 01"
                if path == "/api/v1/files/cloud/info":
                    req_path = query.get("path", [""])[0]
                    if req_path == wrong_s:
                        return _FakeHTTPResponse({"success": True, "data": {"file_id": "wrong-1", "is_dir": True}})
                    if req_path == correct_s and repair_state["created"]:
                        return _FakeHTTPResponse({"success": True, "data": {"file_id": "correct-1", "is_dir": True}})
                    return _FakeHTTPResponse({"success": True, "data": {}})
                if path == "/api/v1/files/cloud/browse":
                    cid = query.get("cid", [""])[0]
                    if cid == "wrong-1" and not repair_state["moved"]:
                        return _FakeHTTPResponse(
                            {"success": True, "data": {"items": [{"name": "Demo.S01E01.mkv", "fid": "v-1", "is_dir": False, "s": 100}]}}
                        )
                    if cid == "correct-1" and repair_state["moved"]:
                        return _FakeHTTPResponse(
                            {"success": True, "data": {"items": [{"name": "Demo.S01E01.mkv", "fid": "v-1", "is_dir": False, "s": 100}]}}
                        )
                    return _FakeHTTPResponse({"success": True, "data": {"items": []}})
                if path == "/api/v1/files/115/browse":
                    return _FakeHTTPResponse({"success": True, "data": {"items": []}})
                if path == "/api/v1/files/115/folder":
                    repair_state["created"] = True
                    return _FakeHTTPResponse({"success": True, "data": {"cid": "correct-1"}})
                if path == "/api/v1/files/115/move":
                    repair_state["moved"] = True
                    return _FakeHTTPResponse({"success": True, "data": {}})
                if path == "/api/v1/files/115/delete":
                    return _FakeHTTPResponse({"success": True, "data": {}})
                raise AssertionError(f"unexpected path: {path}")

            with patch("urllib.request.urlopen", fake_urlopen_repair):
                repair_report = repair_mv3_wrong_root_direct_season_pair(
                    "http://muvyo.example",
                    "example-bearer-token",
                    wrong_root="/已整理/series/series/Demo (2024) {tmdbid=1001}",
                    correct_root="/已整理/series/Demo (2024) {tmdbid=1001}",
                    strm_root=str(Path(tmp) / "cloud-strm" / "series" / "Demo (2024) {tmdbid=1001}"),
                    season=1,
                    expected_episode_count=1,
                    expected_episode_min=1,
                    expected_episode_max=1,
                    expected_rewrite_count=1,
                    approve_repair=True,
                    auth_scheme="bearer",
                )
        self.assertTrue(repair_report["ok"])
        repair_paths = [p for p, _ in seen]
        self.assertIn("/api/v1/files/115/browse", repair_paths)
        self.assertIn("/api/v1/files/115/folder", repair_paths)
        for _path, headers in seen:
            self.assertEqual(headers.get("authorization"), "Bearer example-bearer-token")
            self.assertNotIn("x-api-key", headers)

    def test_relocated_expected_resource_title_clears_selection_index_not_found_on_shortened_list(self) -> None:
        def fake_urlopen(request, timeout):
            path = urllib.parse.urlparse(request.full_url).path
            if path == "/api/v1/resource-search/search":
                return _FakeHTTPResponse(
                    {
                        "success": True,
                        "data": {
                            "engines": ["pansou"],
                            "items": [
                                {"title": "Other Share", "drive_type": "115", "share_link": "http://115.example/s/sw3other"},
                                {"title": "Target Unique Share", "drive_type": "115", "share_link": "http://115.example/s/sw3target", "share_code": "a1b2"},
                            ],
                        },
                    }
                )
            if path == "/api/v1/share-transfer/parse":
                return _FakeHTTPResponse({"success": True, "data": {"provider": "115", "share_code": "sw3target", "receive_code": ""}})
            if path == "/api/v1/share-transfer/browse":
                return _FakeHTTPResponse(
                    {"success": True, "data": {"items": [{"name": "Target.S01E01.mkv", "fid": "fid-1", "is_dir": False, "size": 1000}]}}
                )
            if path == "/api/v1/share-transfer/receive":
                return _FakeHTTPResponse({"success": True, "data": {"received": 1}})
            raise AssertionError(f"unexpected path: {path}")

        with patch("urllib.request.urlopen", fake_urlopen):
            preview = preview_mv3_share(
                "http://muvyo.example",
                "example-token",
                "Target",
                selection_index=5,
                expected_resource_title="Target Unique Share",
                engines=["pansou"],
                storage="115-default",
            )
            receive = receive_mv3_share(
                "http://muvyo.example",
                "example-token",
                "Target",
                selection_index=5,
                expected_resource_title="Target Unique Share",
                engines=["pansou"],
                receive_all_files=True,
                target_path="/未整理",
                storage="115-default",
            )
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["selection_index"], 2)
        self.assertNotIn("selection_index_not_found", preview["warnings"])
        self.assertIn("selection_index_relocated_by_expected_resource_title", preview["warnings"])
        self.assertTrue(receive["ok"])
        self.assertEqual(receive["selection_index"], 2)
        self.assertNotIn("selection_index_not_found", receive["warnings"])
        self.assertIn("selection_index_relocated_by_expected_resource_title", receive["warnings"])

    def test_bearer_auth_scheme_forwarded_through_cloud_search_plan_offline_add_and_cleanups(self) -> None:
        seen_headers: list[dict[str, str]] = []

        def fake_urlopen(request, timeout):
            seen_headers.append({k.lower(): v for k, v in request.header_items()})
            return _FakeHTTPResponse({"success": True, "data": {"items": [], "file_id": "f-1", "is_dir": True}})

        with patch("urllib.request.urlopen", fake_urlopen):
            search_mv3_cloud_files_for_transfer_plan(
                "http://muvyo.example",
                "example-bearer-token",
                {"items": [{"title": "Demo", "tmdbid": 1, "season": 1}]},
                auth_scheme="bearer",
            )
            _execute_mv3_offline_add_one(
                {
                    "mv3_context": {"cloud_drive_slug": "115-default"},
                    "items": [{"priority": 1, "title": "Demo", "proposed_cloud_destination": "/未整理/Demo"}],
                },
                [{"name": "Demo", "magnet_uri": "magnet:?xt=urn:btih:example123", "content_path": "/example-source/Demo"}],
                "http://muvyo.example",
                "example-bearer-token",
                priority=1,
                expected_title="Demo",
                auth_scheme="bearer",
            )
            preview_cloud_hlink_cleanup(
                title="Demo",
                hlink_root="/example-hlink/Demo",
                strm_root="/example-strm/Demo",
                expected_episode_count=1,
                mv3_base_url="http://muvyo.example",
                mv3_token="example-bearer-token",
                mv3_auth_scheme="bearer",
                cloud_media_path="/已整理/series/Demo",
            )
            preview_qb_orphan_torrent_cleanup(
                title="Demo",
                expected_hashes=[],
                source_roots=[],
                hlink_roots=[],
                strm_roots=[],
                expected_episode_count=1,
                qb_base_url="",
                qb_user="",
                qb_pass="",
                mv3_base_url="http://muvyo.example",
                mv3_token="example-bearer-token",
                mv3_auth_scheme="bearer",
                cloud_media_path="/已整理/series/Demo",
            )

        self.assertGreaterEqual(len(seen_headers), 4)
        for headers in seen_headers:
            self.assertEqual(headers.get("authorization"), "Bearer example-bearer-token")
            self.assertNotIn("x-api-key", headers)

    def test_legacy_pansou_timeout_fallback_preserves_channels_into_batch_preview(self) -> None:
        def fake_search(base_url, token, keyword, channels=None, timeout=60):
            if not channels:
                return {"ok": False, "error_type": "TimeoutError", "items": [], "result_count": 0}
            return {
                "ok": True,
                "result_count": 1,
                "items": [
                    {
                        "index": 1,
                        "title": "Demo S01E01 1080p",
                        "channel": "pansou",
                        "source_label": "",
                        "drive_type": "",
                        "size": "1.0 GB",
                        "share_code_available": True,
                    }
                ],
            }

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ScanConfig(
                media_roots=[],
                mv3_base_url="http://mv3.example",
                mv3_token="example-token",
            )
            cloud_report = {
                "items": [
                    {
                        "status": "cloud_strm_not_found",
                        "title": "Demo (2024) {tmdbid=1001}",
                        "tmdbid": 1001,
                        "season": 1,
                        "expected_count": 1,
                        "expected_episodes": [1],
                        "size_bytes": 1_000_000_000,
                        "source_paths": ["/example-source/Demo"],
                    }
                ]
            }
            pipeline = run_batch_pipeline(
                output_dir=tmp,
                run_id="legacy-fallback-preview",
                config=cfg,
                cloud_report=cloud_report,
                execute_share_search=True,
                execute_preview=False,
                actions=BatchPipelineActions(share_search=fake_search),
            )
            preview_phase = next(p for p in pipeline["phases"] if p["name"] == "share-preview")
            preview_report = json.loads(Path(preview_phase["output"]).read_text(encoding="utf-8"))
            self.assertEqual(preview_report["items"][0]["channels"], ["pansou"])
            self.assertIn("--channel pansou", preview_report["items"][0]["command"])

    def test_production_cloud_cleanups_explicitly_send_delete_strm_false(self) -> None:
        posted_delete_bodies: list[dict[str, object]] = []
        state = {"sidecar_deleted": False, "dup_deleted": False}

        def fake_urlopen_sidecar(request, timeout):
            path = urllib.parse.urlparse(request.full_url).path
            if path == "/api/v1/files/115/delete":
                posted_delete_bodies.append(json.loads(request.data.decode("utf-8")))
                state["sidecar_deleted"] = True
                return _FakeHTTPResponse({"success": True, "data": {"deleted": 1}})
            if path == "/api/v1/files/cloud/info":
                return _FakeHTTPResponse({"success": True, "data": {"file_id": "dir-1", "is_dir": True}})
            if path == "/api/v1/files/cloud/browse":
                items = [{"name": "Demo.S01E01.mkv", "fid": "v-1", "is_dir": False, "s": 1000}]
                if not state["sidecar_deleted"]:
                    items.append({"name": "tvshow.nfo", "fid": "nfo-1", "is_dir": False, "s": 10})
                return _FakeHTTPResponse({"success": True, "data": {"items": items}})
            raise AssertionError(f"unexpected path: {path}")

        with patch("urllib.request.urlopen", fake_urlopen_sidecar):
            res_sidecar = cleanup_mv3_cloud_media_sidecars(
                "http://muvyo.example",
                "example-token",
                path="/已整理/series/Demo",
                approve_delete=True,
                expected_delete_count=1,
            )
        self.assertTrue(res_sidecar["ok"])
        self.assertEqual(posted_delete_bodies[-1].get("delete_strm"), False)

        with tempfile.TemporaryDirectory() as tmp:
            season_strm = Path(tmp) / "Demo (2024)" / "Season 1"
            season_strm.mkdir(parents=True)
            (season_strm / "Demo - S01E01.strm").write_text(
                "http://muvyo.example/redirect?path=%2F%E5%B7%B2%E6%95%B4%E7%90%86%2Fseries%2FDemo%2FSeason%201%2FDemo.S01E01.mkv&storage=115-default\n",
                encoding="utf-8",
            )

            def fake_urlopen_dup(request, timeout):
                path = urllib.parse.urlparse(request.full_url).path
                if path == "/api/v1/files/115/delete":
                    posted_delete_bodies.append(json.loads(request.data.decode("utf-8")))
                    state["dup_deleted"] = True
                    return _FakeHTTPResponse({"success": True, "data": {"deleted": 1}})
                if path == "/api/v1/files/cloud/info":
                    return _FakeHTTPResponse({"success": True, "data": {"file_id": "dir-2", "is_dir": True}})
                if path == "/api/v1/files/cloud/browse":
                    items = [{"name": "Demo.S01E01.mkv", "fid": "keep-1", "is_dir": False, "s": 1000}]
                    if not state["dup_deleted"]:
                        items.append({"name": "Demo.S01E01.old.mkv", "fid": "dup-1", "is_dir": False, "s": 900})
                    return _FakeHTTPResponse({"success": True, "data": {"items": items}})
                raise AssertionError(f"unexpected path: {path}")

            with patch("urllib.request.urlopen", fake_urlopen_dup):
                res_dup = cleanup_mv3_cloud_duplicate_videos(
                    "http://muvyo.example",
                    "example-token",
                    season_path="/已整理/series/Demo/Season 1",
                    strm_root=str(season_strm),
                    expected_episode_count=1,
                    approve_delete=True,
                    expected_delete_count=1,
                )
            self.assertTrue(res_dup["ok"])
            self.assertEqual(posted_delete_bodies[-1].get("delete_strm"), False)

    def test_mixed_multiseason_and_root_videos_preserves_season_candidates_for_cloud_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            media_root = Path(tmp) / "TV"
            show = media_root / "Demo Show (2024) {tmdbid=2024}"
            (show / "Season 01").mkdir(parents=True)
            (show / "Season 02").mkdir(parents=True)
            (show / "Season 01" / "Demo.Show.S01E01.mkv").write_bytes(b"0" * 100)
            (show / "Season 02" / "Demo.Show.S02E01.mkv").write_bytes(b"0" * 100)
            (show / "Demo.Show.Special.mkv").write_bytes(b"0" * 50)

            scan_report = scan(
                ScanConfig(
                    media_roots=[str(media_root)],
                    include_qb=False,
                    include_mp=False,
                    min_seed_days=0,
                    min_age_days=0,
                    max_depth=3,
                )
            )
            titles = {c.title for c in scan_report.candidates}
            self.assertIn("Demo Show (2024) {tmdbid=2024} Season 01", titles)
            self.assertIn("Demo Show (2024) {tmdbid=2024} Season 02", titles)

            strm_root = Path(tmp) / "cloud-strm" / "series"
            for season in (1, 2):
                sdir = strm_root / "Demo Show (2024) {tmdbid=2024}" / f"Season {season}"
                sdir.mkdir(parents=True)
                (sdir / f"Demo.Show.S{season:02d}E01.strm").write_text(
                    f"http://muvyo.example/redirect?path=%2F%E5%B7%B2%E6%95%B4%E7%90%86%2Fseries%2FDemo%20Show%2FSeason%20{season}%2FDemo.Show.S{season:02d}E01.mkv\n",
                    encoding="utf-8",
                )

            scan_dict = {
                "candidates": [
                    {
                        "title": c.title,
                        "path": c.path,
                        "status": "candidate_for_cloud_check",
                        "size_bytes": c.size_bytes,
                        "video_count": c.video_count,
                        "seasons": c.seasons,
                        "episode_numbers": c.episode_numbers,
                        "mp": {"tmdbid": 2024, "season": c.seasons[0] if len(c.seasons) == 1 else 0},
                    }
                    for c in scan_report.candidates
                ]
            }
            cloud_report = cloud_check_from_scan_report(scan_dict, [str(strm_root)])
            statuses = {item.season: item.status for item in cloud_report.items if item.season in (1, 2)}
            self.assertEqual(statuses, {1: "cloud_strm_complete", 2: "cloud_strm_complete"})

    def test_collection_only_manifest_succeeds_without_playlist_credentials_or_share_calls(self) -> None:
        class FakeEmbyGroupsClient:
            def __init__(self) -> None:
                self.share_calls = 0
                self.created_collections: list[tuple[str, list[str]]] = []

            def movie_items(self):
                return [
                    {
                        "Id": "m-1",
                        "Name": "Iron Man",
                        "ProductionYear": 2008,
                        "ProviderIds": {"Tmdb": "1726"},
                        "Path": "/example-strm/movie/Iron Man (2008)/Iron Man.strm",
                    }
                ]

            def collections(self):
                return []

            def playlists(self):
                raise AssertionError("playlists() should not be required for collection-only manifest")

            def enabled_users(self):
                raise AssertionError("enabled_users() should not be required for collection-only manifest")

            def create_collection(self, name, item_ids):
                self.created_collections.append((name, list(item_ids)))
                return {"ok": True, "response": {"Id": "col-1"}}

            def collection_items(self, collection_id):
                return [{"Id": "m-1", "Name": "Iron Man"}]

            def share_read_access(self, item_ids, user_ids, actor_user_id, access_token):
                self.share_calls += 1
                raise AssertionError("share_read_access must not be called for collection-only manifest")

        manifest = {
            "version": 1,
            "groups": [
                {
                    "type": "collection",
                    "name": "MCU Collection",
                    "items": [{"tmdb_id": 1726, "title": "Iron Man", "year": 2008}],
                }
            ],
        }
        client = FakeEmbyGroupsClient()
        dry = sync_emby_groups(
            "http://emby.example",
            "example-key",
            manifest,
            approve_sync=False,
            client=client,
        )
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["status"], "ready_for_sync_approval")
        self.assertEqual(dry["blockers"], [])

        executed = sync_emby_groups(
            "http://emby.example",
            "example-key",
            manifest,
            approve_sync=True,
            client=client,
        )
        self.assertTrue(executed["ok"])
        self.assertEqual(executed["status"], "synced_verified")
        self.assertEqual(client.share_calls, 0)
        self.assertEqual(client.created_collections, [("MCU Collection", ["m-1"])])
        self.assertEqual(executed["access"]["skipped"], True)


if __name__ == "__main__":
    unittest.main()
