from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional


def load_env_file(path: Optional[str]) -> Dict[str, str]:
    if not path:
        return {}
    env_path = Path(path)
    if not env_path.exists():
        raise FileNotFoundError(str(env_path))

    values: Dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'\"")
        if key:
            values[key] = value
    return values


def _get(values: Dict[str, str], key: str, default: str = "") -> str:
    return os.environ.get(key, values.get(key, default))


def _split_csv(value: str) -> List[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


@dataclass
class ScanConfig:
    media_roots: List[str]
    output_format: str = "markdown"
    min_seed_days: int = 7
    min_age_days: int = 1
    max_depth: int = 3
    top: int = 100
    qb_base_url: str = ""
    qb_user: str = ""
    qb_pass: str = ""
    mp_base_url: str = ""
    mp_token: str = ""
    mv3_base_url: str = ""
    mv3_token: str = ""
    mv3_auth_scheme: str = "x-api-key"
    manual_completion_file: str = ""
    identity_file: str = ""
    strm_roots: List[str] = field(default_factory=list)
    emby_base_url: str = ""
    emby_key: str = ""
    emby_library_db_path: str = ""
    mode: str = "dry-run"
    include_qb: bool = True
    include_mp: bool = True
    include_emby: bool = False
    path_aliases: Dict[str, str] = field(default_factory=dict)
    exclude_names: List[str] = field(
        default_factory=lambda: [
            "#recycle",
            "@eaDir",
            "@tmp",
            ".deletedByTMM",
            "sample",
            "samples",
            "trailer",
            "trailers",
            "extras",
        ]
    )

    def __post_init__(self) -> None:
        if self.mv3_auth_scheme not in {"x-api-key", "bearer"}:
            raise ValueError(f"unsupported MV3 authentication scheme: {self.mv3_auth_scheme}")


def _resolve_mv3_env_group(values: Dict[str, str]) -> tuple[str, str, str]:
    mv3_base_url = _get(values, "MV3_BASE_URL").strip()
    mv3_token = _get(values, "MV3_API_TOKEN").strip()
    if mv3_base_url or mv3_token:
        mv3_auth_scheme = _get(values, "MV3_AUTH_SCHEME").strip() or "x-api-key"
        return mv3_base_url, mv3_token, mv3_auth_scheme
    muvyo_base_url = _get(values, "MUVYO_BASE_URL").strip()
    muvyo_token = _get(values, "MUVYO_API_TOKEN").strip()
    muvyo_auth_scheme = _get(values, "MUVYO_AUTH_SCHEME").strip() or "x-api-key"
    return muvyo_base_url, muvyo_token, muvyo_auth_scheme


def config_from_env(env_file: Optional[str], media_roots: Iterable[str]) -> ScanConfig:
    values = load_env_file(env_file)
    roots = list(media_roots) or _split_csv(_get(values, "ARCHIVER_MEDIA_ROOTS"))
    mv3_base_url, mv3_token, mv3_auth_scheme = _resolve_mv3_env_group(values)
    return ScanConfig(
        media_roots=roots,
        output_format=_get(values, "ARCHIVER_OUTPUT_FORMAT", "markdown"),
        min_seed_days=int(_get(values, "MIN_SEED_DAYS", "7")),
        min_age_days=int(_get(values, "ARCHIVER_MIN_AGE_DAYS", "1")),
        max_depth=int(_get(values, "ARCHIVER_MAX_DEPTH", "3")),
        top=int(_get(values, "ARCHIVER_TOP", "100")),
        qb_base_url=_get(values, "QB_BASE_URL"),
        qb_user=_get(values, "QB_USERNAME"),
        qb_pass=_get(values, "QB_PASSWORD"),
        mp_base_url=_get(values, "MP_BASE_URL"),
        mp_token=_get(values, "MP_API_TOKEN"),
        mv3_base_url=mv3_base_url,
        mv3_token=mv3_token,
        mv3_auth_scheme=mv3_auth_scheme,
        manual_completion_file=_get(values, "ARCHIVER_MANUAL_COMPLETION_FILE"),
        identity_file=_get(values, "ARCHIVER_IDENTITY_FILE"),
        strm_roots=_split_csv(_get(values, "ARCHIVER_STRM_ROOTS")),
        emby_base_url=_get(values, "EMBY_BASE_URL"),
        emby_key=_get(values, "EMBY_API_KEY"),
        emby_library_db_path=_get(values, "EMBY_LIBRARY_DB_PATH"),
        mode=_get(values, "ARCHIVER_MODE", "dry-run"),
        include_qb=_get(values, "ARCHIVER_INCLUDE_QB", "true").lower() != "false",
        include_mp=_get(values, "ARCHIVER_INCLUDE_MP", "true").lower() != "false",
        include_emby=_get(values, "ARCHIVER_INCLUDE_EMBY", "false").lower() == "true",
        path_aliases=_parse_aliases(_get(values, "ARCHIVER_PATH_ALIASES")),
    )


def db_path_from_env(env_file: Optional[str]) -> str:
    values = load_env_file(env_file)
    return _get(values, "ARCHIVER_DB_PATH", "data/series-cloud-archiver.sqlite3")


def _parse_aliases(value: str) -> Dict[str, str]:
    aliases: Dict[str, str] = {}
    for item in _split_csv(value):
        if "=" not in item:
            continue
        left, right = item.split("=", 1)
        left = left.strip().rstrip("/")
        right = right.strip().rstrip("/")
        if left and right:
            aliases[left] = right
    return aliases
