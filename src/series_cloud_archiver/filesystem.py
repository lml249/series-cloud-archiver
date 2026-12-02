from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Iterable, Iterator, List, NamedTuple, Sequence

from .episode import episode_signal, is_video_file
from .models import FileSystemSeries


class ScanTarget(NamedTuple):
    title: str
    path: Path
    recursive: bool = True


SEASON_DIR_PATTERN = re.compile(r"(?i)^(?:season\s*0*(?P<season>\d{1,3})|s0*(?P<s_season>\d{1,3})|第\s*0*(?P<cn_season>\d{1,3})\s*季)$")


def _is_excluded(path: Path, exclude_names: Sequence[str]) -> bool:
    lowered = path.name.lower()
    return any(lowered == item.lower() for item in exclude_names)


def _iter_video_files(root: Path, max_depth: int, exclude_names: Sequence[str]) -> Iterator[Path]:
    base_depth = len(root.parts)
    for current, dirs, files in os.walk(str(root)):
        current_path = Path(current)
        dirs[:] = [
            name
            for name in dirs
            if not _is_excluded(current_path / name, exclude_names)
            and len((current_path / name).parts) - base_depth <= max_depth
        ]
        for file_name in files:
            path = current_path / file_name
            if is_video_file(path):
                yield path


def _season_number_from_dir_name(name: str) -> int:
    match = SEASON_DIR_PATTERN.match(name.strip())
    if not match:
        return 0
    for value in match.groupdict().values():
        if value:
            return int(value)
    return 0


def _season_child_dirs(series_dir: Path, exclude_names: Sequence[str]) -> List[ScanTarget]:
    targets: List[ScanTarget] = []
    for child in sorted(series_dir.iterdir(), key=lambda item: item.name.casefold()):
        if not child.is_dir() or _is_excluded(child, exclude_names):
            continue
        season = _season_number_from_dir_name(child.name)
        if not season:
            continue
        targets.append(ScanTarget(title=f"{series_dir.name} Season {season:02d}", path=child))
    return targets


def _root_level_video_files(series_dir: Path, exclude_names: Sequence[str]) -> List[Path]:
    return [
        child
        for child in sorted(series_dir.iterdir(), key=lambda item: item.name.casefold())
        if child.is_file() and not _is_excluded(child, exclude_names) and is_video_file(child)
    ]


def _scan_targets(series_dir: Path, exclude_names: Sequence[str]) -> List[ScanTarget]:
    season_targets = _season_child_dirs(series_dir, exclude_names)
    if not season_targets:
        return [ScanTarget(title=series_dir.name, path=series_dir, recursive=True)]
    root_videos = _root_level_video_files(series_dir, exclude_names)
    if not root_videos:
        return season_targets
    if len(season_targets) == 1:
        only_season = _season_number_from_dir_name(season_targets[0].path.name)
        root_seasons = set(episode_signal([video.name for video in root_videos]).seasons)
        if not root_seasons or root_seasons == {only_season}:
            return [ScanTarget(title=series_dir.name, path=series_dir, recursive=True)]
    return [*season_targets, ScanTarget(title=series_dir.name, path=series_dir, recursive=False)]


def scan_series_roots(
    roots: Iterable[str],
    max_depth: int,
    min_age_days: int,
    exclude_names: Sequence[str],
) -> List[FileSystemSeries]:
    now = os.path.getmtime("/") if Path("/").exists() else 0
    now = max(now, __import__("time").time())
    results: List[FileSystemSeries] = []

    for root_value in roots:
        root = Path(root_value)
        if not root.exists():
            continue

        direct_children = [child for child in root.iterdir() if child.is_dir() and not _is_excluded(child, exclude_names)]
        series_dirs = direct_children or [root]

        for series_dir in series_dirs:
            for target in _scan_targets(series_dir, exclude_names):
                if target.recursive:
                    videos = list(_iter_video_files(target.path, max_depth=max_depth, exclude_names=exclude_names))
                else:
                    videos = [
                        child
                        for child in sorted(target.path.iterdir(), key=lambda item: item.name.casefold())
                        if child.is_file() and not _is_excluded(child, exclude_names) and is_video_file(child)
                    ]
                if not videos:
                    continue
                total_size = 0
                latest_mtime = 0.0
                names = [target.title, target.path.name]
                for video in videos:
                    try:
                        stat = video.stat()
                    except OSError:
                        continue
                    total_size += stat.st_size
                    latest_mtime = max(latest_mtime, stat.st_mtime)
                    names.append(video.name)
                if not total_size:
                    continue
                age_days = max(0.0, (now - latest_mtime) / 86400.0)
                if age_days < min_age_days:
                    continue
                results.append(
                    FileSystemSeries(
                        title=target.title,
                        path=str(target.path),
                        size_bytes=total_size,
                        video_count=len(videos),
                        latest_mtime=latest_mtime,
                        age_days=age_days,
                        signal=episode_signal(names),
                    )
                )
    return results
