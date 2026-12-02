import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from series_cloud_archiver.cli import main
from series_cloud_archiver.cleanup_verify import _embedded_subtitle_stream_is_chinese
from series_cloud_archiver.emby import EmbyClient
from series_cloud_archiver.emby_movies import (
    MCU_INFINITY_SAGA_PLAYLIST,
    merge_emby_movie_versions,
    sync_mcu_infinity_saga_playlist,
)
from series_cloud_archiver.mcu_movies import (
    INFINITY_SAGA_MOVIES,
    MCUMovie,
    audit_mcu_cloud_report,
    build_mcu_candidate_plan,
    classify_movie_candidate,
    match_movie_from_leaf,
    verify_mcu_movie_strm,
)
from series_cloud_archiver.movie_ingest import MovieIngestActions, run_mcu_movie_ingest
from series_cloud_archiver.mv3 import execute_mv3_movie_organize_transfer_from_browse_report


class InfinitySagaManifestTest(unittest.TestCase):
    def test_manifest_has_23_unique_movies_in_theatrical_order(self) -> None:
        self.assertEqual([movie.order for movie in INFINITY_SAGA_MOVIES], list(range(1, 24)))
        self.assertEqual(len({movie.tmdb_id for movie in INFINITY_SAGA_MOVIES}), 23)
        self.assertEqual(INFINITY_SAGA_MOVIES[0].english_title, "Iron Man")
        self.assertEqual(INFINITY_SAGA_MOVIES[-1].english_title, "Spider-Man: Far From Home")


class MovieStrmVerificationTest(unittest.TestCase):
    def test_accepts_one_movie_strm_without_leaking_redirect_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mv3" / "strm" / "movie" / "钢铁侠 (2008) {tmdbid=1726}"
            root.mkdir(parents=True)
            (root / "钢铁侠 (2008) - UHD - BluRay - HEVC - Atmos - TrueHD 7.1 - PTer.strm").write_text(
                "http://mv3.example/redirect?path=/已整理/movie/钢铁侠%20(2008)%20%7Btmdbid%3D1726%7D/"
                "Iron.Man.2008.2160p.UHD.BluRay.REMUX-PTer.mkv&pickcode=movie-secret",
                encoding="utf-8",
            )

            report = verify_mcu_movie_strm(order=1, strm_root=str(root))
            rendered = json.dumps(report, ensure_ascii=False)

            self.assertTrue(report["ok"])
            self.assertEqual(report["summary"]["strm_file_count"], 1)
            self.assertEqual(report["movie"]["tmdb_id"], 1726)
            self.assertIn("/已整理/movie/钢铁侠 (2008) {tmdbid=1726}", report["item"]["target_path"])
            self.assertNotIn("movie-secret", rendered)
            self.assertNotIn("pickcode=", rendered)
            self.assertNotIn("http://mv3.example/redirect", rendered)

    def test_rejects_multiple_movie_strm_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mv3" / "strm" / "movie" / "钢铁侠 (2008) {tmdbid=1726}"
            root.mkdir(parents=True)
            for index in range(2):
                (root / f"钢铁侠 (2008) 2160p REMUX version-{index}.strm").write_text(
                    "/已整理/movie/钢铁侠 (2008) {tmdbid=1726}/Iron.Man.2008.2160p.REMUX.mkv",
                    encoding="utf-8",
                )

            report = verify_mcu_movie_strm(order=1, strm_root=str(root))

            self.assertFalse(report["ok"])
            self.assertIn("movie_strm_file_count_mismatch", report["blockers"])

    def test_rejects_unresolved_direct_url_without_reporting_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mv3" / "strm" / "movie" / "钢铁侠 (2008) {tmdbid=1726}"
            root.mkdir(parents=True)
            (root / "钢铁侠 (2008) 2160p REMUX.strm").write_text(
                "https://private.example/media/Iron.Man.2008.2160p.REMUX.mkv?token=movie-secret",
                encoding="utf-8",
            )

            report = verify_mcu_movie_strm(order=1, strm_root=str(root))
            rendered = json.dumps(report, ensure_ascii=False)

            self.assertFalse(report["ok"])
            self.assertIn("movie_strm_target_path_unresolved", report["blockers"])
            self.assertNotIn("private.example", rendered)
            self.assertNotIn("movie-secret", rendered)

    def test_accepts_moviepilot_localized_root_alias_with_exact_year_and_tmdb(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mv3" / "strm" / "movie" / "美国队长 (2011) {tmdbid=1771}"
            root.mkdir(parents=True)
            (root / "美国队长 (2011) - UHD - BluRay - HEVC - Atmos - PTer.strm").write_text(
                "http://mv3.example/redirect?path=/已整理/movie/美国队长%20(2011)%20%7Btmdbid%3D1771%7D/"
                "Captain.America.The.First.Avenger.2011.2160p.UHD.BluRay.REMUX-PTer.mkv&pickcode=secret",
                encoding="utf-8",
            )

            report = verify_mcu_movie_strm(order=5, strm_root=str(root))

            self.assertTrue(report["ok"])
            self.assertEqual(report["movie"]["title"], "美国队长：复仇者先锋")
            self.assertEqual(report["item"]["leaf_tmdb_id"], 1771)

    def test_accepts_moviepilot_renamed_leaf_that_matches_verified_root_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mv3" / "strm" / "movie" / "美国队长 (2011) {tmdbid=1771}"
            root.mkdir(parents=True)
            (root / "美国队长 (2011) - UHD - BluRay - HEVC - Atmos - PTer.strm").write_text(
                "http://mv3.example/redirect?path=/已整理/movie/美国队长%20(2011)%20%7Btmdbid%3D1771%7D/"
                "美国队长%20(2011)%20-%20UHD%20-%20BluRay%20-%20HEVC%20-%20Atmos%20-%20PTer.mkv&pickcode=secret",
                encoding="utf-8",
            )

            report = verify_mcu_movie_strm(order=5, strm_root=str(root))

            self.assertTrue(report["ok"])
            self.assertTrue(report["item"]["leaf_identity_verified"])


class MovieCandidatePolicyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.movie = INFINITY_SAGA_MOVIES[0]

    def test_accepts_verified_2160p_uhd_bluray_remux(self) -> None:
        candidate = classify_movie_candidate(
            self.movie,
            {
                "name": "Iron.Man.2008.2160p.UHD.BluRay.REMUX.HEVC-PTer.mkv",
                "extension": "MKV",
                "resolution": "2160p",
                "mediaSource": "Blu-ray REMUX",
                "groupFamily": "PTer",
            },
            chinese_subtitle_verified=True,
        )

        self.assertTrue(candidate["direct_container_ready"])
        self.assertTrue(candidate["chinese_subtitle_verified"])
        self.assertTrue(candidate["eligible"])
        self.assertEqual(candidate["source_type"], "remux")

    def test_accepts_verified_2160p_bluray_x265_encode(self) -> None:
        candidate = classify_movie_candidate(
            self.movie,
            {
                "name": "Iron.Man.2008.2160p.UHD.BluRay.x265.10bit-GROUP.mkv",
                "extension": "mkv",
                "resolution": "2160p",
                "mediaSource": "UHD Blu-ray Encode",
            },
            chinese_subtitle_verified=True,
        )

        self.assertTrue(candidate["eligible"])
        self.assertEqual(candidate["source_type"], "x265_encode")

    def test_rejects_iso_web_1080p_and_unverified_subtitles(self) -> None:
        cases = [
            ("Iron.Man.2008.2160p.UHD.BluRay.iso", "ISO", "2160p", "UHD Blu-ray ISO", "iso_not_supported"),
            ("Iron.Man.2008.2160p.WEB-DL.x265.mkv", "MKV", "2160p", "WEB-DL", "web_source_not_allowed"),
            ("Iron.Man.2008.1080p.BluRay.REMUX.mkv", "MKV", "1080p", "Blu-ray REMUX", "resolution_not_2160p"),
        ]
        for name, extension, resolution, source, blocker in cases:
            with self.subTest(name=name):
                candidate = classify_movie_candidate(
                    self.movie,
                    {"name": name, "extension": extension, "resolution": resolution, "mediaSource": source},
                    chinese_subtitle_verified=True,
                )
                self.assertFalse(candidate["eligible"])
                self.assertIn(blocker, candidate["blockers"])

        unverified = classify_movie_candidate(
            self.movie,
            {
                "name": "Iron.Man.2008.2160p.UHD.BluRay.REMUX.HEVC-PTer.mkv",
                "extension": "MKV",
                "resolution": "2160p",
                "mediaSource": "Blu-ray REMUX",
                "subtitleEvidence": "group",
            },
        )
        self.assertFalse(unverified["eligible"])
        self.assertEqual(unverified["release_group_hint"], "")
        self.assertIn("embedded_chinese_subtitle_unverified", unverified["blockers"])

    def test_explicit_1080p_metadata_cannot_be_overridden_by_4k_filename(self) -> None:
        candidate = classify_movie_candidate(
            self.movie,
            {
                "name": "Iron.Man.2008.4K.UHD.BluRay.REMUX-PTer.mkv",
                "resolution": "1080p",
                "mediaSource": "Blu-ray REMUX",
            },
            chinese_subtitle_verified=True,
        )

        self.assertFalse(candidate["eligible"])
        self.assertIn("resolution_not_2160p", candidate["blockers"])

    def test_release_group_is_preserved_but_never_proves_subtitles(self) -> None:
        candidate = classify_movie_candidate(
            self.movie,
            {
                "name": "Iron.Man.2008.2160p.UHD.BluRay.REMUX.HEVC-PTer.mkv",
                "extension": "MKV",
                "resolution": "2160p",
                "mediaSource": "Blu-ray REMUX",
                "groupFamily": "PTer",
                "subtitleEvidence": "group",
            },
        )

        self.assertEqual(candidate["release_group_hint"], "PTer")
        self.assertFalse(candidate["chinese_subtitle_verified"])
        self.assertFalse(candidate["eligible"])


class MovieIdentityTest(unittest.TestCase):
    def test_leaf_filename_overrides_swapped_outer_folder_association(self) -> None:
        movies = (
            MCUMovie(26, 4, "永恒族", "Eternals", 2021, 524434),
            MCUMovie(27, 4, "蜘蛛侠：英雄无归", "Spider-Man: No Way Home", 2021, 634649),
        )

        eternals = match_movie_from_leaf(
            "Eternals.2021.2160p.BluRay.REMUX.HEVC-FGT.mkv",
            movies,
        )
        no_way_home = match_movie_from_leaf(
            "Spider-Man.No.Way.Home.2021.2160p.UHD.BluRay.REMUX-FraMeSToR.mkv",
            movies,
        )

        self.assertEqual(eternals.tmdb_id, 524434)
        self.assertEqual(no_way_home.tmdb_id, 634649)

    def test_audit_reassigns_versions_from_leaf_names(self) -> None:
        report = {
            "films": [
                {
                    "id": "mcu-01",
                    "order": 1,
                    "emby": False,
                    "versions": [
                        {
                            "name": "The.Incredible.Hulk.2008.2160p.UHD.BluRay.REMUX-PTer.mkv",
                            "extension": "MKV",
                            "resolution": "2160p",
                            "mediaSource": "Blu-ray REMUX",
                            "groupFamily": "PTer",
                        }
                    ],
                },
                {
                    "id": "mcu-02",
                    "order": 2,
                    "emby": False,
                    "versions": [
                        {
                            "name": "Iron.Man.2008.2160p.UHD.BluRay.REMUX-PTer.mkv",
                            "extension": "MKV",
                            "resolution": "2160p",
                            "mediaSource": "Blu-ray REMUX",
                            "groupFamily": "PTer",
                        }
                    ],
                },
            ]
        }

        audit = audit_mcu_cloud_report(report)
        by_order = {item["order"]: item for item in audit["items"]}

        self.assertEqual(by_order[1]["candidates"][0]["name"], "Iron.Man.2008.2160p.UHD.BluRay.REMUX-PTer.mkv")
        self.assertEqual(by_order[2]["candidates"][0]["name"], "The.Incredible.Hulk.2008.2160p.UHD.BluRay.REMUX-PTer.mkv")


class MovieSubtitleLanguagePolicyTest(unittest.TestCase):
    def test_accepts_supported_chinese_language_codes(self) -> None:
        for language in ("chi", "zho", "chs", "cht", "zh", "zh-CN", "zh-Hant"):
            with self.subTest(language=language):
                self.assertTrue(
                    _embedded_subtitle_stream_is_chinese(
                        {"codec_type": "subtitle", "language": language, "title": ""}
                    )
                )

    def test_title_can_identify_chinese_when_language_is_missing(self) -> None:
        self.assertTrue(
            _embedded_subtitle_stream_is_chinese(
                {"codec_type": "subtitle", "language": "", "title": "繁體中文"}
            )
        )
        self.assertFalse(
            _embedded_subtitle_stream_is_chinese(
                {"codec_type": "subtitle", "language": "", "title": ""}
            )
        )


class MovieCandidatePlanTest(unittest.TestCase):
    def test_plan_uses_known_release_then_remux_and_encode_searches(self) -> None:
        audit = audit_mcu_cloud_report(
            {
                "films": [
                    {
                        "order": 1,
                        "emby": False,
                        "versions": [
                            {
                                "name": "Iron.Man.2008.2160p.UHD.BluRay.REMUX.HEVC-PTer.mkv",
                                "extension": "MKV",
                                "resolution": "2160p",
                                "mediaSource": "Blu-ray REMUX",
                                "groupFamily": "PTer",
                            }
                        ],
                    }
                ]
            }
        )

        plan = build_mcu_candidate_plan(audit, order=1)

        self.assertEqual(plan["movie"]["tmdb_id"], 1726)
        self.assertEqual(plan["search_keywords"][0], "Iron.Man.2008.2160p.UHD.BluRay.REMUX.HEVC-PTer.mkv")
        self.assertIn("Iron Man 2008 2160p REMUX", plan["search_keywords"])
        self.assertIn("Iron Man 2008 2160p BluRay x265", plan["search_keywords"])
        self.assertIn("钢铁侠 2008 2160p REMUX", plan["search_keywords"])
        self.assertIn("钢铁侠 2008 2160p BluRay x265", plan["search_keywords"])
        self.assertTrue(plan["dry_run"])


class MovieCLIContractTest(unittest.TestCase):
    def test_cli_writes_readonly_audit_and_candidate_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cloud_report = root / "cloud.json"
            audit_report = root / "audit.json"
            candidate_plan = root / "candidate.json"
            cloud_report.write_text(
                json.dumps(
                    {
                        "films": [
                            {
                                "order": 1,
                                "emby": False,
                                "versions": [
                                    {
                                        "name": "Iron.Man.2008.2160p.UHD.BluRay.REMUX.HEVC-PTer.mkv",
                                        "extension": "MKV",
                                        "resolution": "2160p",
                                        "mediaSource": "Blu-ray REMUX",
                                        "groupFamily": "PTer",
                                    }
                                ],
                            },
                            {"order": 11, "emby": True, "versions": []},
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            audit_code = main(
                [
                    "mcu-movie-audit",
                    "--cloud-report",
                    str(cloud_report),
                    "--verified-emby-tmdb-id",
                    "99861",
                    "--format",
                    "json",
                    "--output",
                    str(audit_report),
                ]
            )
            plan_code = main(
                [
                    "mcu-movie-candidate-plan",
                    "--audit-report",
                    str(audit_report),
                    "--order",
                    "1",
                    "--format",
                    "json",
                    "--output",
                    str(candidate_plan),
                ]
            )

            self.assertEqual(audit_code, 0)
            self.assertEqual(plan_code, 0)
            audit = json.loads(audit_report.read_text(encoding="utf-8"))
            plan = json.loads(candidate_plan.read_text(encoding="utf-8"))
            self.assertEqual(audit["item_count"], 23)
            self.assertEqual(audit["summary"]["chinese_subtitle_verified_count"], 1)
            self.assertEqual(plan["movie"]["tmdb_id"], 1726)
            self.assertTrue(plan["dry_run"])

    def test_cli_exposes_separate_receive_and_organize_approvals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / ".env"
            plan_file = root / "plan.json"
            output = root / "run.json"
            env_file.write_text("MV3_BASE_URL=http://mv3.example\nMV3_API_TOKEN=test-token\n", encoding="utf-8")
            plan_file.write_text(
                json.dumps(
                    {
                        "movie": {
                            "order": 1,
                            "phase": 1,
                            "title": "钢铁侠",
                            "english_title": "Iron Man",
                            "year": 2008,
                            "tmdb_id": 1726,
                        },
                        "search_keywords": ["Iron Man 2008 2160p REMUX"],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            with patch(
                "series_cloud_archiver.cli.run_mcu_movie_ingest",
                return_value={"ok": True, "status": "organized_strm_pending_metadata", "blockers": []},
            ) as runner:
                code = main(
                    [
                        "mcu-movie-ingest-run",
                        "--env-file",
                        str(env_file),
                        "--plan",
                        str(plan_file),
                        "--probe-bin",
                        "/example-app/ffprobe-wrapper",
                        "--approve-receive",
                        "--approve-organize",
                        "--format",
                        "json",
                        "--output",
                        str(output),
                    ]
                )

            self.assertEqual(code, 0)
            self.assertTrue(runner.call_args.kwargs["approve_receive"])
            self.assertTrue(runner.call_args.kwargs["approve_organize"])
            self.assertFalse(runner.call_args.kwargs["resume_staging"])

    def test_cli_exposes_movie_version_merge_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / ".env"
            output = root / "merge.json"
            env_file.write_text(
                "EMBY_BASE_URL=http://emby.example\nEMBY_API_KEY=test-token\n",
                encoding="utf-8",
            )

            with patch(
                "series_cloud_archiver.cli.merge_emby_movie_versions",
                return_value={"ok": True, "status": "merged_verified", "blockers": []},
            ) as runner:
                code = main(
                    [
                        "emby-mcu-movie-merge-versions",
                        "--env-file",
                        str(env_file),
                        "--tmdb-id",
                        "1726",
                        "--user-id",
                        "user-1",
                        "--existing-item-id",
                        "existing-1",
                        "--strm-item-id",
                        "strm-1",
                        "--approve-merge",
                        "--format",
                        "json",
                        "--output",
                        str(output),
                    ]
                )

            self.assertEqual(code, 0)
            self.assertEqual(runner.call_args.args, ("http://emby.example", "test-token"))
            self.assertEqual(runner.call_args.kwargs["tmdb_id"], 1726)
            self.assertEqual(runner.call_args.kwargs["user_id"], "user-1")
            self.assertEqual(runner.call_args.kwargs["existing_item_id"], "existing-1")
            self.assertEqual(runner.call_args.kwargs["strm_item_id"], "strm-1")
            self.assertTrue(runner.call_args.kwargs["approve_merge"])

    def test_cli_exposes_incremental_playlist_sync_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / ".env"
            output = root / "playlist.json"
            env_file.write_text(
                "EMBY_BASE_URL=http://emby.example\nEMBY_API_KEY=test-token\n",
                encoding="utf-8",
            )

            with patch(
                "series_cloud_archiver.cli.sync_mcu_infinity_saga_playlist",
                return_value={"ok": True, "status": "synced_verified", "blockers": []},
            ) as runner:
                code = main(
                    [
                        "emby-mcu-playlist-sync",
                        "--env-file",
                        str(env_file),
                        "--user-id",
                        "user-1",
                        "--verified-tmdb-id",
                        "1726",
                        "--verified-tmdb-id",
                        "1724",
                        "--approve-sync",
                        "--format",
                        "json",
                        "--output",
                        str(output),
                    ]
                )

            self.assertEqual(code, 0)
            self.assertEqual(runner.call_args.args, ("http://emby.example", "test-token"))
            self.assertEqual(runner.call_args.kwargs["user_id"], "user-1")
            self.assertEqual(runner.call_args.kwargs["verified_tmdb_ids"], [1726, 1724])
            self.assertTrue(runner.call_args.kwargs["approve_sync"])


class MovieIngestRunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = {
            "movie": {
                "order": 1,
                "phase": 1,
                "title": "钢铁侠",
                "english_title": "Iron Man",
                "year": 2008,
                "tmdb_id": 1726,
            },
            "search_keywords": ["Iron Man 2008 2160p REMUX"],
        }
        self.calls = []

    def actions(self, *, subtitle_ok: bool = True, selected_name: str = "Iron.Man.2008.2160p.UHD.BluRay.REMUX-PTer.mkv") -> MovieIngestActions:
        def preview(**kwargs):
            self.calls.append(("preview", kwargs))
            return {
                "ok": True,
                "selected": {"title": "Iron Man 2008 2160p REMUX"},
                "browse": {
                    "ok": True,
                    "items": [
                        {
                            "index": 1,
                            "kind": "file",
                            "media_kind": "video",
                            "name": selected_name,
                        }
                    ],
                },
            }

        def receive(**kwargs):
            self.calls.append(("receive", kwargs))
            return {"ok": True, "target_path": kwargs["target_path"]}

        def browse(**kwargs):
            self.calls.append(("browse", kwargs))
            return {
                "ok": True,
                "path": kwargs["path"],
                "items": [
                    {
                        "index": 1,
                        "kind": "file",
                        "media_kind": "video",
                        "name": selected_name,
                        "file_id": "movie-file-1",
                    }
                ],
            }

        def audit(**kwargs):
            self.calls.append(("audit", kwargs))
            return {
                "ok": subtitle_ok,
                "summary": {
                    "cloud_video_file_count": 1,
                    "files_with_chinese_embedded_subtitle_count": 1 if subtitle_ok else 0,
                    "missing_chinese_embedded_subtitle_count": 0 if subtitle_ok else 1,
                    "probe_failed_count": 0,
                },
                "blockers": [] if subtitle_ok else ["embedded_chinese_subtitle_missing"],
            }

        def organize(**kwargs):
            self.calls.append(("organize", kwargs))
            return {"ok": True, "tmdb_id": kwargs["tmdb_id"], "file_count": 1}

        return MovieIngestActions(preview, receive, browse, audit, organize)

    def test_default_run_is_preview_only(self) -> None:
        report = run_mcu_movie_ingest(
            self.plan,
            mv3_base_url="http://mv3.example",
            mv3_token="test-token",
            actions=self.actions(),
        )

        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "waiting_receive_approval")
        self.assertEqual([name for name, _kwargs in self.calls], ["preview"])

    def test_preview_enters_one_unique_nested_folder_before_selecting_movie(self) -> None:
        selected_name = "Iron.Man.2008.2160p.UHD.BluRay.REMUX-PTer.mkv"

        def preview(**kwargs):
            self.calls.append(("preview", kwargs))
            if not kwargs.get("browse_cid"):
                return {
                    "ok": True,
                    "selected": {"title": "Iron Man 2008"},
                    "browse": {
                        "ok": True,
                        "items": [
                            {
                                "index": 1,
                                "kind": "folder",
                                "media_kind": "folder",
                                "name": "Iron Man (2008)",
                                "file_id": "folder-1",
                            }
                        ],
                    },
                }
            return {
                "ok": True,
                "selected": {"title": "Iron Man 2008"},
                "browse_cid": kwargs["browse_cid"],
                "browse": {
                    "ok": True,
                    "items": [
                        {
                            "index": 1,
                            "kind": "file",
                            "media_kind": "video",
                            "name": selected_name,
                        }
                    ],
                },
            }

        actions = self.actions(selected_name=selected_name)
        nested_actions = MovieIngestActions(
            preview,
            actions.receive_share,
            actions.browse_cloud,
            actions.audit_subtitles,
            actions.organize_movie,
        )

        report = run_mcu_movie_ingest(
            self.plan,
            mv3_base_url="http://mv3.example",
            mv3_token="test-token",
            approve_receive=True,
            actions=nested_actions,
        )

        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "subtitle_verified_waiting_organize_approval")
        self.assertEqual([name for name, _kwargs in self.calls], ["preview", "preview", "receive", "browse", "audit"])
        self.assertEqual(self.calls[1][1]["browse_cid"], "folder-1")
        self.assertEqual(self.calls[2][1]["browse_cid"], "folder-1")
        self.assertEqual(report["stages"]["share_preview_nested"][0]["browse_cid"], "folder-1")

    def test_preview_does_not_enter_mixed_folder_and_video_layout(self) -> None:
        def preview(**kwargs):
            self.calls.append(("preview", kwargs))
            return {
                "ok": True,
                "selected": {"title": "Iron Man 2008"},
                "browse": {
                    "ok": True,
                    "items": [
                        {
                            "index": 1,
                            "kind": "folder",
                            "media_kind": "folder",
                            "name": "nested",
                            "file_id": "folder-1",
                        },
                        {
                            "index": 2,
                            "kind": "file",
                            "media_kind": "video",
                            "name": "Iron.Man.2008.2160p.UHD.BluRay.REMUX-PTer.mkv",
                        },
                    ],
                },
            }

        actions = self.actions()
        mixed_actions = MovieIngestActions(
            preview,
            actions.receive_share,
            actions.browse_cloud,
            actions.audit_subtitles,
            actions.organize_movie,
        )

        report = run_mcu_movie_ingest(
            self.plan,
            mv3_base_url="http://mv3.example",
            mv3_token="test-token",
            approve_receive=True,
            actions=mixed_actions,
        )

        self.assertFalse(report["ok"])
        self.assertIn("selected_feature_video_not_found", report["blockers"])
        self.assertEqual([name for name, _kwargs in self.calls], ["preview"])

    def test_preview_rejects_multiple_feature_videos_before_receive(self) -> None:
        def preview(**kwargs):
            self.calls.append(("preview", kwargs))
            return {
                "ok": True,
                "selected": {"title": "Iron Man 2008"},
                "browse": {
                    "ok": True,
                    "items": [
                        {
                            "index": 1,
                            "kind": "file",
                            "media_kind": "video",
                            "name": "Iron.Man.2008.2160p.UHD.BluRay.REMUX-PTer.mkv",
                        },
                        {
                            "index": 2,
                            "kind": "file",
                            "media_kind": "video",
                            "name": "Iron.Man.2008.Directors.Cut.2160p.UHD.BluRay.REMUX-PTer.mkv",
                        },
                    ],
                },
            }

        actions = self.actions()
        multiple_actions = MovieIngestActions(
            preview,
            actions.receive_share,
            actions.browse_cloud,
            actions.audit_subtitles,
            actions.organize_movie,
        )

        report = run_mcu_movie_ingest(
            self.plan,
            mv3_base_url="http://mv3.example",
            mv3_token="test-token",
            approve_receive=True,
            actions=multiple_actions,
        )

        self.assertFalse(report["ok"])
        self.assertIn("share_preview_requires_exactly_one_feature_video", report["blockers"])
        self.assertEqual([name for name, _kwargs in self.calls], ["preview"])

    def test_web_candidate_blocks_before_receive(self) -> None:
        report = run_mcu_movie_ingest(
            self.plan,
            mv3_base_url="http://mv3.example",
            mv3_token="test-token",
            approve_receive=True,
            actions=self.actions(selected_name="Iron.Man.2008.2160p.WEB-DL.x265-GROUP.mkv"),
        )

        self.assertFalse(report["ok"])
        self.assertIn("web_source_not_allowed", report["blockers"])
        self.assertEqual([name for name, _kwargs in self.calls], ["preview"])

    def test_missing_embedded_chinese_stops_before_organize(self) -> None:
        report = run_mcu_movie_ingest(
            self.plan,
            mv3_base_url="http://mv3.example",
            mv3_token="test-token",
            approve_receive=True,
            approve_organize=True,
            probe_binary="/example-app/ffprobe-wrapper",
            actions=self.actions(subtitle_ok=False),
        )

        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "blocked_embedded_chinese_subtitles")
        self.assertEqual([name for name, _kwargs in self.calls], ["preview", "receive", "browse", "audit"])

    def test_approved_run_organizes_only_after_all_gates_pass(self) -> None:
        report = run_mcu_movie_ingest(
            self.plan,
            mv3_base_url="http://mv3.example",
            mv3_token="test-token",
            approve_receive=True,
            approve_organize=True,
            probe_binary="/example-app/ffprobe-wrapper",
            actions=self.actions(),
        )

        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "organized_strm_pending_metadata")
        self.assertEqual([name for name, _kwargs in self.calls], ["preview", "receive", "browse", "audit", "organize"])
        organize = self.calls[-1][1]
        self.assertEqual(organize["tmdb_id"], 1726)
        self.assertEqual(organize["target_dir"], "/已整理")
        self.assertEqual(organize["strm_dir"], "/strm")

    def test_organize_requires_receive_or_explicit_resume(self) -> None:
        report = run_mcu_movie_ingest(
            self.plan,
            mv3_base_url="http://mv3.example",
            mv3_token="test-token",
            approve_organize=True,
            actions=self.actions(),
        )

        self.assertFalse(report["ok"])
        self.assertIn("organize_requires_receive_or_resume", report["blockers"])
        self.assertEqual(self.calls, [])


class MV3MovieOrganizeAdapterTest(unittest.TestCase):
    def test_single_movie_transfer_does_not_require_episode_numbers(self) -> None:
        calls = []

        class Response:
            status = 200
            headers = {"content-type": "application/json"}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                return json.dumps({"success": True, "data": {"success_count": 1, "failed_count": 0}}).encode()

        def fake_urlopen(request, timeout):
            calls.append((request.full_url, json.loads(request.data.decode("utf-8"))))
            return Response()

        browse_report = {
            "ok": True,
            "path": "/未整理/MCU/01-Iron-Man-2008",
            "items": [
                {
                    "kind": "file",
                    "media_kind": "video",
                    "name": "Iron.Man.2008.2160p.UHD.BluRay.REMUX-PTer.mkv",
                    "file_id": "movie-file-1",
                }
            ],
        }

        with patch("urllib.request.urlopen", fake_urlopen):
            report = execute_mv3_movie_organize_transfer_from_browse_report(
                "http://mv3.example",
                "test-token",
                browse_report,
                target_dir="/已整理",
                strm_dir="/strm",
                tmdb_id=1726,
            )

        self.assertTrue(report["ok"])
        self.assertEqual(report["media_kind"], "movie")
        self.assertEqual(report["video_file_count"], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["tmdb_id"], 1726)

    def test_archive_movie_transfer_can_explicitly_copy_without_moving_source(self) -> None:
        calls = []

        class Response:
            status = 200
            headers = {"content-type": "application/json"}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                return json.dumps({"success": True, "data": {"success_count": 1, "failed_count": 0}}).encode()

        def fake_urlopen(request, timeout):
            calls.append(json.loads(request.data.decode("utf-8")))
            return Response()

        browse_report = {
            "ok": True,
            "path": "/example-cloud/archive/Iron Man 2008 PTer",
            "items": [
                {
                    "kind": "file",
                    "media_kind": "video",
                    "name": "Iron.Man.2008.2160p.UHD.BluRay.REMUX-PTer.mkv",
                    "file_id": "movie-file-1",
                }
            ],
        }

        with patch("urllib.request.urlopen", fake_urlopen):
            report = execute_mv3_movie_organize_transfer_from_browse_report(
                "http://mv3.example",
                "test-token",
                browse_report,
                target_dir="/已整理",
                strm_dir="/strm",
                tmdb_id=1726,
                mode="copy",
            )

        self.assertTrue(report["ok"])
        self.assertEqual(calls[0]["mode"], "copy")
        self.assertEqual(calls[0]["files"][0]["source_file_id"], "movie-file-1")

    def test_movie_transfer_blocks_multiple_feature_videos_without_writing(self) -> None:
        browse_report = {
            "ok": True,
            "path": "/未整理/MCU/01-Iron-Man-2008",
            "items": [
                {"kind": "file", "media_kind": "video", "name": "Iron.Man.2008.Part1.mkv", "file_id": "1"},
                {"kind": "file", "media_kind": "video", "name": "Iron.Man.2008.Part2.mkv", "file_id": "2"},
            ],
        }

        with patch("urllib.request.urlopen") as urlopen:
            report = execute_mv3_movie_organize_transfer_from_browse_report(
                "http://mv3.example",
                "test-token",
                browse_report,
                target_dir="/已整理",
                strm_dir="/strm",
                tmdb_id=1726,
            )

        self.assertFalse(report["ok"])
        self.assertIn("movie_requires_exactly_one_video", report["blockers"])
        urlopen.assert_not_called()


class EmbyMovieVersionTest(unittest.TestCase):
    class FakeClient:
        def __init__(self) -> None:
            self.merge_calls = []
            self.grouped = False
            self.movies = [
                {
                    "Id": "existing-1",
                    "Type": "Movie",
                    "Name": "Iron Man",
                    "Path": "/example-service/library/Iron Man (2008)/Iron Man.mkv",
                    "ProviderIds": {"Tmdb": "1726"},
                    "MediaSources": [{"Id": "source-local", "Path": "/example-service/library/Iron Man.mkv"}],
                },
                {
                    "Id": "strm-1",
                    "Type": "Movie",
                    "Name": "Iron Man",
                    "Path": "/example-service/strm/movie/Iron Man (2008)/Iron Man.strm",
                    "ProviderIds": {"Tmdb": "1726"},
                    "MediaSources": [{"Id": "source-strm", "Path": "/example-service/strm/movie/Iron Man.strm"}],
                },
            ]

        def movie_items(self, user_id=""):
            if user_id and self.grouped:
                return [dict(self.movies[0])]
            return list(self.movies)

        def playback_info(self, item_id, user_id):
            sources = []
            if self.grouped and item_id == "existing-1" and user_id:
                sources = self.movies[0]["MediaSources"] + self.movies[1]["MediaSources"]
            return {"ok": True, "http_status": 200, "media_sources": sources}

        def merge_versions(self, item_ids):
            self.merge_calls.append(list(item_ids))
            self.grouped = True
            return {"ok": True, "http_status": 200, "response": {}}

    def test_merge_defaults_to_dry_run(self) -> None:
        client = self.FakeClient()

        report = merge_emby_movie_versions(
            "http://emby.example",
            "test-token",
            tmdb_id=1726,
            user_id="user-1",
            existing_item_id="existing-1",
            strm_item_id="strm-1",
            client=client,
        )

        self.assertTrue(report["ok"])
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["status"], "ready_for_merge_approval")
        self.assertEqual(client.merge_calls, [])

    def test_approved_merge_preserves_existing_as_first_id_and_verifies_two_sources(self) -> None:
        client = self.FakeClient()

        report = merge_emby_movie_versions(
            "http://emby.example",
            "test-token",
            tmdb_id=1726,
            user_id="user-1",
            existing_item_id="existing-1",
            strm_item_id="strm-1",
            approve_merge=True,
            client=client,
        )

        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "merged_verified")
        self.assertEqual(client.merge_calls, [["existing-1", "strm-1"]])
        self.assertEqual(report["verification"]["canonical_poster_count"], 1)
        self.assertEqual(report["verification"]["playback_media_source_count"], 2)
        self.assertTrue(report["verification"]["has_original_source"])
        self.assertTrue(report["verification"]["has_strm_source"])

    def test_merge_is_idempotent_when_versions_are_already_grouped(self) -> None:
        client = self.FakeClient()
        client.merge_versions(["existing-1", "strm-1"])
        client.merge_calls.clear()

        report = merge_emby_movie_versions(
            "http://emby.example",
            "test-token",
            tmdb_id=1726,
            user_id="user-1",
            existing_item_id="existing-1",
            strm_item_id="strm-1",
            approve_merge=True,
            client=client,
        )

        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "already_merged")
        self.assertEqual(client.merge_calls, [])

    def test_client_posts_merge_ids_in_existing_then_strm_order(self) -> None:
        calls = []

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b""

        def fake_urlopen(request, timeout):
            calls.append((request.get_method(), request.full_url))
            return Response()

        with patch("urllib.request.urlopen", fake_urlopen):
            result = EmbyClient("http://emby.example", "test-token").merge_versions(["existing-1", "strm-1"])

        self.assertTrue(result["ok"])
        self.assertEqual(calls[0][0], "POST")
        self.assertIn("/emby/Videos/MergeVersions", calls[0][1])
        self.assertIn("Ids=existing-1%2Cstrm-1", calls[0][1])
        self.assertNotIn("test-token", json.dumps(result))


class EmbyInfinitySagaPlaylistTest(unittest.TestCase):
    class FakeClient:
        def __init__(self, *, playlist_exists: bool = False) -> None:
            self.mutations = []
            self.movie_item_user_ids = []
            self.movies = [
                {"Id": "movie-1", "Type": "Movie", "Name": "Iron Man", "ProviderIds": {"Tmdb": "1726"}},
                {"Id": "movie-2", "Type": "Movie", "Name": "The Incredible Hulk", "ProviderIds": {"Tmdb": "1724"}},
                {"Id": "movie-3", "Type": "Movie", "Name": "Iron Man 2", "ProviderIds": {"Tmdb": "10138"}},
            ]
            self.playlist = {"Id": "playlist-1", "Name": MCU_INFINITY_SAGA_PLAYLIST} if playlist_exists else None
            self.entries = []
            if playlist_exists:
                self.entries = [
                    {"Id": "movie-3", "PlaylistItemId": "entry-3"},
                    {"Id": "unmanaged-extra", "PlaylistItemId": "entry-extra"},
                    {"Id": "movie-1", "PlaylistItemId": "entry-1"},
                ]

        def movie_items(self, user_id=""):
            self.movie_item_user_ids.append(user_id)
            return list(self.movies)

        def playlists(self, user_id=""):
            return [dict(self.playlist)] if self.playlist else []

        def playlist_items(self, playlist_id, user_id=""):
            return [dict(item) for item in self.entries]

        def create_playlist(self, name, item_ids, user_id=""):
            self.mutations.append(("create", list(item_ids)))
            self.playlist = {"Id": "playlist-1", "Name": name}
            self.entries = [
                {"Id": item_id, "PlaylistItemId": f"entry-{index}"}
                for index, item_id in enumerate(item_ids, start=1)
            ]
            return {"ok": True, "http_status": 200, "response": {"Id": "playlist-1"}}

        def remove_playlist_items(self, playlist_id, entry_ids, user_id=""):
            self.mutations.append(("remove", list(entry_ids)))
            self.entries = [item for item in self.entries if item["PlaylistItemId"] not in set(entry_ids)]
            return {"ok": True, "http_status": 200, "response": {}}

        def add_playlist_items(self, playlist_id, item_ids, user_id=""):
            self.mutations.append(("add", list(item_ids)))
            start = len(self.entries) + 1
            self.entries.extend(
                {"Id": item_id, "PlaylistItemId": f"entry-added-{start + index}"}
                for index, item_id in enumerate(item_ids)
            )
            return {"ok": True, "http_status": 200, "response": {}}

        def move_playlist_item(self, playlist_id, entry_id, new_index):
            self.mutations.append(("move", entry_id, new_index))
            current = next(item for item in self.entries if item["PlaylistItemId"] == entry_id)
            self.entries.remove(current)
            self.entries.insert(new_index, current)
            return {"ok": True, "http_status": 200, "response": {}}

    def test_playlist_sync_defaults_to_dry_run(self) -> None:
        client = self.FakeClient()

        report = sync_mcu_infinity_saga_playlist(
            "http://emby.example",
            "test-token",
            user_id="user-1",
            verified_tmdb_ids=[1726, 1724],
            client=client,
        )

        self.assertTrue(report["ok"])
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["desired_item_ids"], ["movie-1", "movie-2"])
        self.assertEqual(client.mutations, [])
        self.assertEqual(client.movie_item_user_ids, ["user-1"])

    def test_playlist_create_and_repeat_are_idempotent(self) -> None:
        client = self.FakeClient()

        first = sync_mcu_infinity_saga_playlist(
            "http://emby.example",
            "test-token",
            user_id="user-1",
            verified_tmdb_ids=[1726, 1724, 10138],
            approve_sync=True,
            client=client,
        )
        mutation_count = len(client.mutations)
        second = sync_mcu_infinity_saga_playlist(
            "http://emby.example",
            "test-token",
            user_id="user-1",
            verified_tmdb_ids=[1726, 1724, 10138],
            approve_sync=True,
            client=client,
        )

        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        self.assertEqual([item["Id"] for item in client.entries], ["movie-1", "movie-2", "movie-3"])
        self.assertEqual(len(client.mutations), mutation_count)

    def test_playlist_sync_removes_extra_adds_missing_and_reorders(self) -> None:
        client = self.FakeClient(playlist_exists=True)

        report = sync_mcu_infinity_saga_playlist(
            "http://emby.example",
            "test-token",
            user_id="user-1",
            verified_tmdb_ids=[1726, 1724, 10138],
            approve_sync=True,
            client=client,
        )

        self.assertTrue(report["ok"])
        self.assertEqual([item["Id"] for item in client.entries], ["movie-1", "movie-2", "movie-3"])
        self.assertTrue(any(call[0] == "remove" for call in client.mutations))
        self.assertTrue(any(call[0] == "add" for call in client.mutations))
        self.assertTrue(any(call[0] == "move" for call in client.mutations))


if __name__ == "__main__":
    unittest.main()
