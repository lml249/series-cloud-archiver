from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import asdict, dataclass
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .cleanup_verify import resolve_strm_target_path
from .path_safety import looks_like_strm_side_path


@dataclass(frozen=True)
class MCUMovie:
    order: int
    phase: int
    title: str
    english_title: str
    year: int
    tmdb_id: int

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


INFINITY_SAGA_MOVIES: Tuple[MCUMovie, ...] = (
    MCUMovie(1, 1, "钢铁侠", "Iron Man", 2008, 1726),
    MCUMovie(2, 1, "无敌浩克", "The Incredible Hulk", 2008, 1724),
    MCUMovie(3, 1, "钢铁侠2", "Iron Man 2", 2010, 10138),
    MCUMovie(4, 1, "雷神", "Thor", 2011, 10195),
    MCUMovie(5, 1, "美国队长：复仇者先锋", "Captain America: The First Avenger", 2011, 1771),
    MCUMovie(6, 1, "复仇者联盟", "The Avengers", 2012, 24428),
    MCUMovie(7, 2, "钢铁侠3", "Iron Man 3", 2013, 68721),
    MCUMovie(8, 2, "雷神2：黑暗世界", "Thor: The Dark World", 2013, 76338),
    MCUMovie(9, 2, "美国队长2：冬日战士", "Captain America: The Winter Soldier", 2014, 100402),
    MCUMovie(10, 2, "银河护卫队", "Guardians of the Galaxy", 2014, 118340),
    MCUMovie(11, 2, "复仇者联盟2：奥创纪元", "Avengers: Age of Ultron", 2015, 99861),
    MCUMovie(12, 2, "蚁人", "Ant-Man", 2015, 102899),
    MCUMovie(13, 3, "美国队长3：内战", "Captain America: Civil War", 2016, 271110),
    MCUMovie(14, 3, "奇异博士", "Doctor Strange", 2016, 284052),
    MCUMovie(15, 3, "银河护卫队2", "Guardians of the Galaxy Vol. 2", 2017, 283995),
    MCUMovie(16, 3, "蜘蛛侠：英雄归来", "Spider-Man: Homecoming", 2017, 315635),
    MCUMovie(17, 3, "雷神3：诸神黄昏", "Thor: Ragnarok", 2017, 284053),
    MCUMovie(18, 3, "黑豹", "Black Panther", 2018, 284054),
    MCUMovie(19, 3, "复仇者联盟3：无限战争", "Avengers: Infinity War", 2018, 299536),
    MCUMovie(20, 3, "蚁人2：黄蜂女现身", "Ant-Man and the Wasp", 2018, 363088),
    MCUMovie(21, 3, "惊奇队长", "Captain Marvel", 2019, 299537),
    MCUMovie(22, 3, "复仇者联盟4：终局之战", "Avengers: Endgame", 2019, 299534),
    MCUMovie(23, 3, "蜘蛛侠：英雄远征", "Spider-Man: Far From Home", 2019, 429617),
)


_DIRECT_EXTENSIONS = {"mkv", "mp4"}
_REJECTED_NAME_MARKERS = ("sample", "trailer", "featurette", "extras", "bonus")


class _ReportDataParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._capture = False
        self.fragments: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attributes = dict(attrs)
        if tag.lower() == "script" and attributes.get("id") == "report-data":
            self._capture = True

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._capture:
            self._capture = False

    def handle_data(self, data: str) -> None:
        if self._capture:
            self.fragments.append(data)


def load_mcu_cloud_report(path: str) -> Dict[str, object]:
    report_path = Path(path)
    text = report_path.read_text(encoding="utf-8")
    if report_path.suffix.lower() == ".json":
        payload = json.loads(text)
    else:
        parser = _ReportDataParser()
        parser.feed(text)
        if not parser.fragments:
            raise ValueError("cloud report does not contain script#report-data")
        payload = json.loads("".join(parser.fragments))
    if not isinstance(payload, dict):
        raise ValueError("cloud report must contain a JSON object")
    return payload


def movie_by_order(order: int, movies: Sequence[MCUMovie] = INFINITY_SAGA_MOVIES) -> Optional[MCUMovie]:
    return next((movie for movie in movies if movie.order == int(order)), None)


def match_movie_from_leaf(name: str, movies: Sequence[MCUMovie] = INFINITY_SAGA_MOVIES) -> Optional[MCUMovie]:
    leaf = PurePosixPath(str(name or "")).name
    normalized_leaf = _compact_title(leaf)
    matches: List[Tuple[int, MCUMovie]] = []
    for movie in movies:
        if str(movie.year) not in leaf:
            continue
        aliases = [_compact_title(alias) for alias in _movie_aliases(movie)]
        matched_aliases = [alias for alias in aliases if alias and alias in normalized_leaf]
        if matched_aliases:
            matches.append((max(len(alias) for alias in matched_aliases), movie))
    if not matches:
        return None
    matches.sort(key=lambda item: (item[0], len(_compact_title(item[1].english_title))), reverse=True)
    if len(matches) > 1 and matches[0][0] == matches[1][0]:
        return None
    return matches[0][1]


def classify_movie_candidate(
    movie: MCUMovie,
    raw: Dict[str, object],
    *,
    chinese_subtitle_verified: bool = False,
) -> Dict[str, object]:
    name = PurePosixPath(str(raw.get("name") or raw.get("path") or "")).name
    extension = str(raw.get("extension") or PurePosixPath(name).suffix.lstrip(".")).lower()
    resolution = str(raw.get("resolution") or "")
    media_source = str(raw.get("mediaSource") or raw.get("media_source") or "")
    combined = f"{name} {resolution} {media_source}".lower()
    release_group = str(raw.get("groupFamily") or raw.get("group") or raw.get("release_group") or "")
    matched_movie = match_movie_from_leaf(name)
    blockers: List[str] = []

    iso_requires_remux = extension == "iso"
    if iso_requires_remux:
        blockers.append("iso_not_supported")
    elif extension not in _DIRECT_EXTENSIONS:
        blockers.append("container_not_supported")
    if re.search(r"\bweb(?:[ ._-]?(?:dl|rip))?\b|\b(?:dsnp|nf|amzn)\b", combined):
        blockers.append("web_source_not_allowed")
    resolution_is_2160p = bool(re.search(r"\b(?:2160p?|4k)\b|3840\s*[xX]\s*2160", resolution))
    filename_is_2160p = bool(re.search(r"\b(?:2160p|4k)\b", name, re.IGNORECASE))
    if (resolution and not resolution_is_2160p) or (not resolution and not filename_is_2160p):
        blockers.append("resolution_not_2160p")
    if any(marker in combined for marker in _REJECTED_NAME_MARKERS):
        blockers.append("non_feature_video")

    has_disc_source = bool(re.search(r"\b(?:uhd|blu[ ._-]?ray|bluray)\b", combined))
    if has_disc_source and "remux" in combined:
        source_type = "remux"
    elif has_disc_source and re.search(r"\b(?:x265|h[ ._-]?265|hevc)\b", combined):
        source_type = "x265_encode"
    else:
        source_type = "rejected"
        blockers.append("bluray_source_unverified")

    if matched_movie is None:
        blockers.append("leaf_identity_unresolved")
    elif matched_movie.tmdb_id != movie.tmdb_id:
        blockers.append("leaf_identity_mismatch")
    if not chinese_subtitle_verified:
        blockers.append("embedded_chinese_subtitle_unverified")

    direct_container_ready = not any(
        blocker
        in {
            "iso_not_supported",
            "container_not_supported",
            "web_source_not_allowed",
            "resolution_not_2160p",
            "non_feature_video",
            "bluray_source_unverified",
            "leaf_identity_unresolved",
            "leaf_identity_mismatch",
        }
        for blocker in blockers
    )
    return {
        "name": name,
        "source_path": str(raw.get("path") or raw.get("source_path") or ""),
        "extension": extension.upper(),
        "resolution": resolution,
        "media_source": media_source,
        "source_type": source_type,
        "cloud_available": True,
        "direct_container_ready": direct_container_ready,
        "iso_requires_remux": iso_requires_remux,
        "chinese_subtitle_verified": bool(chinese_subtitle_verified),
        "release_group_hint": release_group,
        "eligible": direct_container_ready and bool(chinese_subtitle_verified),
        "blockers": sorted(set(blockers)),
    }


def audit_mcu_cloud_report(
    report: Dict[str, object],
    *,
    probe_reports: Optional[Sequence[Dict[str, object]]] = None,
    verified_emby_tmdb_ids: Optional[Iterable[int]] = None,
) -> Dict[str, object]:
    films = [
        item
        for item in report.get("films", [])
        if isinstance(item, dict) and 1 <= int(item.get("order") or 0) <= len(INFINITY_SAGA_MOVIES)
    ]
    versions = [version for film in films for version in film.get("versions", []) if isinstance(version, dict)]
    versions_by_tmdb: Dict[int, List[Dict[str, object]]] = {}
    unmatched_versions: List[Dict[str, object]] = []
    verified_probe_keys = _verified_probe_keys(probe_reports or [])
    for version in versions:
        name = PurePosixPath(str(version.get("name") or version.get("path") or "")).name
        matched = match_movie_from_leaf(name)
        if matched is None:
            unmatched_versions.append(_public_raw_candidate(version))
            continue
        versions_by_tmdb.setdefault(matched.tmdb_id, []).append(version)

    emby_by_order = {int(film.get("order") or 0): bool(film.get("emby")) for film in films}
    verified_emby = {int(item) for item in (verified_emby_tmdb_ids or []) if int(item) > 0}
    items: List[Dict[str, object]] = []
    for movie in INFINITY_SAGA_MOVIES:
        candidates = []
        for version in versions_by_tmdb.get(movie.tmdb_id, []):
            verified = _candidate_has_verified_probe(version, verified_probe_keys)
            candidates.append(classify_movie_candidate(movie, version, chinese_subtitle_verified=verified))
        candidates.sort(key=_candidate_rank, reverse=True)
        emby_present = emby_by_order.get(movie.order, False)
        emby_subtitle_verified = movie.tmdb_id in verified_emby
        items.append(
            {
                **movie.to_dict(),
                "emby_present": emby_present,
                "emby_chinese_subtitle_verified": emby_subtitle_verified,
                "cloud_available": bool(candidates),
                "direct_container_ready": any(bool(candidate.get("direct_container_ready")) for candidate in candidates),
                "iso_requires_remux": any(bool(candidate.get("iso_requires_remux")) for candidate in candidates),
                "chinese_subtitle_verified": emby_subtitle_verified
                or any(bool(candidate.get("chinese_subtitle_verified")) for candidate in candidates),
                "release_group_hints": sorted(
                    {str(candidate.get("release_group_hint")) for candidate in candidates if candidate.get("release_group_hint")}
                ),
                "eligible_candidate_count": sum(1 for candidate in candidates if candidate.get("eligible")),
                "candidates": candidates,
            }
        )

    return {
        "mode": "readonly-mcu-infinity-saga-movie-audit",
        "ok": not unmatched_versions,
        "scope": "infinity_saga",
        "item_count": len(items),
        "summary": {
            "cloud_available_count": sum(1 for item in items if item["cloud_available"]),
            "direct_container_ready_count": sum(1 for item in items if item["direct_container_ready"]),
            "iso_requires_remux_count": sum(1 for item in items if item["iso_requires_remux"]),
            "chinese_subtitle_verified_count": sum(1 for item in items if item["chinese_subtitle_verified"]),
            "eligible_candidate_movie_count": sum(1 for item in items if item["eligible_candidate_count"]),
            "emby_present_count": sum(1 for item in items if item["emby_present"]),
            "unmatched_version_count": len(unmatched_versions),
        },
        "items": items,
        "unmatched_versions": unmatched_versions,
        "warnings": ["leaf_filename_identity_required"] if unmatched_versions else [],
        "safety": "readonly report classification only; no MV3, MoviePilot, Emby, cloud, STRM, or filesystem write is performed",
    }


def build_mcu_candidate_plan(audit: Dict[str, object], *, order: int) -> Dict[str, object]:
    item = next(
        (row for row in audit.get("items", []) if isinstance(row, dict) and int(row.get("order") or 0) == int(order)),
        None,
    )
    if not item:
        raise ValueError(f"MCU movie order not found: {order}")
    known_names = [
        str(candidate.get("name") or "")
        for candidate in item.get("candidates", [])
        if isinstance(candidate, dict) and candidate.get("direct_container_ready") and candidate.get("name")
    ]
    title = str(item.get("title") or "")
    english_title = str(item.get("english_title") or "")
    year = int(item.get("year") or 0)
    keywords = _dedupe_strings(
        known_names
        + [
            f"{english_title} {year} 2160p REMUX",
            f"{english_title} {year} 2160p BluRay x265",
            f"{title} {year} 2160p REMUX",
            f"{title} {year} 2160p BluRay x265",
        ]
    )
    return {
        "mode": "readonly-mcu-movie-candidate-plan",
        "ok": True,
        "dry_run": True,
        "movie": {key: item.get(key) for key in ("order", "phase", "title", "english_title", "year", "tmdb_id")},
        "search_keywords": keywords,
        "known_candidates": item.get("candidates", []),
        "hard_policy": {
            "containers": ["MKV", "MP4"],
            "resolution": "2160p",
            "sources": ["Blu-ray/UHD Remux", "Blu-ray/UHD x265 Encode"],
            "reject": ["ISO", "WEB", "1080p", "sidecar-only subtitles", "multiple feature videos"],
            "embedded_subtitle_policy": "required",
        },
        "safety": "readonly candidate planning only; no MV3 search, receive, organize, STRM generation, MoviePilot scrape, or Emby request is performed",
    }


def verify_mcu_movie_strm(*, order: int, strm_root: str) -> Dict[str, object]:
    movie = movie_by_order(order)
    root = Path(strm_root)
    blockers: List[str] = []
    if movie is None:
        blockers.append("manifest_movie_not_found")
    if not looks_like_strm_side_path(strm_root):
        blockers.append("movie_strm_root_must_be_strm_side")
    if not root.is_dir():
        blockers.append("movie_strm_root_missing")

    files = sorted(root.rglob("*.strm")) if root.is_dir() else []
    if len(files) != 1:
        blockers.append("movie_strm_file_count_mismatch")

    target_path = ""
    leaf_match: Optional[MCUMovie] = None
    if len(files) == 1:
        try:
            content = files[0].read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            content = ""
            blockers.append("movie_strm_read_failed")
        if not content:
            blockers.append("movie_strm_target_empty")
        else:
            resolved_target = resolve_strm_target_path(content)
            if urllib.parse.urlparse(resolved_target).scheme.lower() in {"http", "https"}:
                blockers.append("movie_strm_target_path_unresolved")
            else:
                target_path = resolved_target
                leaf_match = match_movie_from_leaf(PurePosixPath(target_path).name)

    expected_prefix = ""
    leaf_identity_verified = False
    if movie is not None:
        expected_suffix = f" ({movie.year}) {{tmdbid={movie.tmdb_id}}}"
        root_identity_ok = root.name.endswith(expected_suffix) and len(root.name) > len(expected_suffix)
        library_title = root.name[: -len(expected_suffix)] if root_identity_ok else ""
        expected_prefix = f"/已整理/movie/{root.name}" if root_identity_ok else ""
        if not root_identity_ok or root.parent.name.lower() != "movie":
            blockers.append("movie_strm_root_identity_mismatch")
        if target_path and (not expected_prefix or not _normalized_path_has_prefix(target_path, expected_prefix)):
            blockers.append("movie_strm_target_prefix_mismatch")
        leaf_identity_verified = bool(
            target_path
            and (
                (leaf_match is not None and leaf_match.tmdb_id == movie.tmdb_id)
                or _leaf_matches_library_title(target_path, library_title, movie.year)
            )
        )
        if target_path and not leaf_identity_verified:
            blockers.append("movie_strm_leaf_identity_mismatch")

    item = {
        "file": str(files[0]) if len(files) == 1 else "",
        "target_path": target_path,
        "leaf_tmdb_id": leaf_match.tmdb_id if leaf_match is not None else 0,
        "leaf_identity_verified": leaf_identity_verified,
        "redirect_url_redacted": True,
    }
    return {
        "mode": "readonly-mcu-movie-strm-verify",
        "ok": not blockers,
        "movie": movie.to_dict() if movie is not None else {"order": int(order or 0)},
        "strm_root": strm_root,
        "expected_target_prefix": expected_prefix,
        "summary": {"strm_file_count": len(files)},
        "item": item,
        "blockers": sorted(set(blockers)),
        "warnings": [],
        "safety": (
            "readonly MCU movie STRM verification only; redirect URLs and pickcodes are never written to the report. "
            "No MV3, MoviePilot, Emby, cloud, STRM, or filesystem write is performed"
        ),
    }


def render_mcu_movie_report(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    lines = [
        "# MCU Infinity Saga Movie Audit",
        "",
        f"- OK: `{bool(report.get('ok'))}`",
        f"- Movies: `{report.get('item_count', 0)}`",
        f"- Cloud available: `{summary.get('cloud_available_count', 0)}`",
        f"- Direct container ready: `{summary.get('direct_container_ready_count', 0)}`",
        f"- Chinese subtitle verified: `{summary.get('chinese_subtitle_verified_count', 0)}`",
        f"- Eligible cloud candidates: `{summary.get('eligible_candidate_movie_count', 0)}`",
        "",
        "| Order | Movie | Cloud | Direct | ISO | Chinese verified | Groups |",
        "| ---: | --- | --- | --- | --- | --- | --- |",
    ]
    for item in report.get("items", []):
        if not isinstance(item, dict):
            continue
        lines.append(
            "| {order} | {title} ({year}) | {cloud} | {direct} | {iso} | {subtitle} | {groups} |".format(
                order=item.get("order", ""),
                title=_escape_markdown(str(item.get("title") or "")),
                year=item.get("year", ""),
                cloud=bool(item.get("cloud_available")),
                direct=bool(item.get("direct_container_ready")),
                iso=bool(item.get("iso_requires_remux")),
                subtitle=bool(item.get("chinese_subtitle_verified")),
                groups=_escape_markdown(", ".join(str(value) for value in item.get("release_group_hints", []))),
            )
        )
    return "\n".join(lines)


def render_mcu_candidate_plan(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    movie = report.get("movie") if isinstance(report.get("movie"), dict) else {}
    lines = [
        "# MCU Movie Candidate Plan",
        "",
        f"- Movie: `{movie.get('title', '')} ({movie.get('year', '')})`",
        f"- TMDB: `{movie.get('tmdb_id', 0)}`",
        "- Dry run: `true`",
        "",
        "## Search Keywords",
        "",
    ]
    lines.extend(f"- `{keyword}`" for keyword in report.get("search_keywords", []))
    return "\n".join(lines)


def render_mcu_movie_strm_verification(report: Dict[str, object], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    movie = report.get("movie") if isinstance(report.get("movie"), dict) else {}
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    return "\n".join(
        [
            "# MCU Movie STRM Verification",
            "",
            f"- Movie: `{movie.get('title', '')} ({movie.get('year', '')})`",
            f"- TMDB: `{movie.get('tmdb_id', 0)}`",
            f"- STRM files: `{summary.get('strm_file_count', 0)}`",
            f"- OK: `{bool(report.get('ok'))}`",
        ]
    )


def _candidate_rank(candidate: Dict[str, object]) -> Tuple[int, int, int, int]:
    return (
        int(bool(candidate.get("eligible"))),
        int(bool(candidate.get("chinese_subtitle_verified"))),
        2 if candidate.get("source_type") == "remux" else 1 if candidate.get("source_type") == "x265_encode" else 0,
        int(bool(candidate.get("release_group_hint"))),
    )


def _movie_aliases(movie: MCUMovie) -> List[str]:
    aliases = [movie.english_title, movie.title]
    if movie.english_title.lower().startswith("the "):
        aliases.append(movie.english_title[4:])
    return aliases


def _compact_title(value: str) -> str:
    return "".join(character.casefold() for character in str(value or "") if character.isalnum())


def _verified_probe_keys(reports: Sequence[Dict[str, object]]) -> set[str]:
    keys: set[str] = set()

    def visit(value: object) -> None:
        if isinstance(value, dict):
            if value.get("has_chinese_embedded_subtitle") and value.get("ok", True):
                for field in ("name", "target_path", "source_path"):
                    text = str(value.get(field) or "")
                    if text:
                        keys.add(text)
                        keys.add(PurePosixPath(text).name)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    for report in reports:
        visit(report)
    return keys


def _candidate_has_verified_probe(raw: Dict[str, object], verified_keys: set[str]) -> bool:
    values = [str(raw.get("name") or ""), str(raw.get("path") or raw.get("source_path") or "")]
    return any(value in verified_keys or PurePosixPath(value).name in verified_keys for value in values if value)


def _public_raw_candidate(raw: Dict[str, object]) -> Dict[str, object]:
    return {
        "name": PurePosixPath(str(raw.get("name") or raw.get("path") or "")).name,
        "extension": str(raw.get("extension") or ""),
        "resolution": str(raw.get("resolution") or ""),
        "media_source": str(raw.get("mediaSource") or raw.get("media_source") or ""),
        "release_group_hint": str(raw.get("groupFamily") or raw.get("group") or ""),
        "blockers": ["leaf_identity_unresolved"],
    }


def _dedupe_strings(values: Iterable[str]) -> List[str]:
    output: List[str] = []
    seen = set()
    for value in values:
        normalized = str(value or "").strip()
        if normalized and normalized not in seen:
            output.append(normalized)
            seen.add(normalized)
    return output


def _escape_markdown(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def _normalized_path_has_prefix(path: str, prefix: str) -> bool:
    normalized = str(path or "").strip().replace("\\", "/").rstrip("/")
    expected = str(prefix or "").strip().replace("\\", "/").rstrip("/")
    return normalized == expected or normalized.startswith(expected + "/")


def _leaf_matches_library_title(path: str, library_title: str, year: int) -> bool:
    leaf = PurePosixPath(str(path or "")).name
    return bool(library_title) and str(year) in leaf and _compact_title(library_title) in _compact_title(leaf)
