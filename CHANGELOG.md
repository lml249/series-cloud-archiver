# Changelog

All notable changes to `series-cloud-archiver` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- **Muvyo v4.x (v4.2.3+ native engine) compatibility** (while preserving MediaVault 3.x backward compatibility):
  - **Configuration & Auth Scheme**:
    - Added `MV3_AUTH_SCHEME` (`x-api-key` default or `bearer`) to `ScanConfig` with strict validation and full end-to-end forwarding across all MV3 API helpers, CLI commands, batch runners, and MCU movie ingest flows.
    - Added atomic group-alias fallback for `MUVYO_BASE_URL` / `MUVYO_API_TOKEN` / `MUVYO_AUTH_SCHEME` when both `MV3_BASE_URL` and `MV3_API_TOKEN` are unset (never mixing variables across groups).
  - **Probes & Native Capability Discovery**:
    - Updated `mv3-check` (`probe_mv3`) to probe `/api/v1/system/health` and `/api/v1/system/info` first and report sanitized `server_version`, `server_engine`, and `api_discovery_mode` (`openapi` / `native_v4` / `unknown`).
    - Updated `mv3-capabilities` (`inspect_mv3_capabilities`) to keep OpenAPI discovery first and automatically fall back to readonly Muvyo v4 native endpoint probes (`/api/v1/system/health`, `/api/v1/system/info`, `/api/v1/cloud-drive/instances`, `/api/v1/share-transfer/drives`, `/api/v1/resource-search/search-modes`, `/api/v1/strm/config`), preserving HTTP `401`/`403` auth errors without guessing POST schemas.
    - Extended `mv3-instances` default probe paths with `/api/v1/system/health`, `/api/v1/share-transfer/drives`, and `/api/v1/resource-search/search-modes`.
  - **Resource Search, Multi-Drive Gates & Batch Replay**:
    - Added `--engine` (repeatable) and `--drive-type` CLI flags and API parameters across resource search, share search planning, share preview/receive, batch preview/pipeline, and MCU movie ingest.
    - Enforced strict mutual exclusion between legacy `--channel` and v4 `--engine` (`search_channel_and_engine_mutually_exclusive`).
    - Added v4 response parsing for `engines`, redacted `engine_details` (`key`/`label`/`status`/`count`), `drive_type` (with `pan_type` fallback), `source_label`, `size_bytes`, `resolution`, `video_codec`, `audio_codec`, `hdr`, `needs_resolve`, `unlock_points`, and `owned`; prevented diagnostic arrays such as `engine_details` from ever being parsed as search candidates.
    - Added explicit cross-drive conflict blocking (`share_drive_type_storage_mismatch` / `share_provider_storage_mismatch` / `drive_type_mismatch`), duplicate-title ambiguity blocking (`ambiguous_expected_resource_title`), connector-resolve blocking (`selected_resource_requires_connector_resolve`), and `size_bytes`-aware candidate ranking in `transfer_plan.py`.
    - Closed the batch candidate replay loop: `batch_runner.py` preserves `engines`/`drive_type`/`source_label`/`size_bytes`/`needs_resolve`; `batch_pipeline.py` and `cli.py` preserve fallback channel filters on legacy timeout recovery; `batch_preview.py` forwards effective search filters without turning display labels into `--channel`; `batch_transfer.py` forwards `expected_resource_title`, `engines`, `drive_type`, and `auth_scheme`; `movie_ingest.py` automatically binds the preview-selected resource title before receive.
  - **115 Receive-Code Inference, Redaction & Write Gates**:
    - Added strict 115-only receive-code fallback in `_resolve_mv3_share`: after `parse` succeeds without an explicit receive code, a 4-character ASCII alphanumeric `item["share_code"]` differing from `parsed_share_code` is inferred solely for `browse` and `receive` (never `parse`, never for non-115 providers, never from `shareId`/`share_id`, and never written in plaintext to reports).
    - Extended `SENSITIVE_KEY_RE` to redact `pwd`, `shareId`, and `share_id` (case-insensitive).
    - Hardened `receive_mv3_share` pre-write gates so any failure in `search`, `parse`, `browse`, provider/storage match, or v4 channel misuse guarantees zero `POST /api/v1/share-transfer/receive` calls.
  - **Multi-Drive Subtitle Audit & Safe Fallbacks**:
    - Updated `audit_mv3_cloud_embedded_subtitles` to prefer `GET /api/v1/files/cloud/strm-url` in memory before `ffprobe`, falling back to 115 `/redirect` only after confirming the route is unsupported on a known 115 storage (never swallowing `401`/`403`, file-level `404`, timeouts, or non-115 storage errors).
    - Restricted `_read_cloud_folder_status` fallback to `/api/v1/files/115/browse` strictly to known 115 storages.
    - Hardened `_sanitize_cloud_path_for_report`, `_cloud_path_from_strm_content`, `_protected_cloud_file_names_from_strm_root`, and `cleanup_verify._strm_target_path` to strip query parameters (`pickcode`, `storage`, `sign`, `token`, etc.) prior to single-pass URL unquoting so STRM verification and duplicate cleanup reports never leak raw query strings.
    - Updated all production `_mv3_delete_115` cleanup calls to pass explicit `delete_strm=False` so cloud cleanup never cascades STRM deletion on Muvyo v4 while keeping `_mv3_delete_115` optional parameter compatibility.
  - **Scanner & Emby Group Hardening**:
    - Preserved individual season folder candidates in `filesystem.py` when a multi-season series root also contains root-level videos so `cloud-check` does not drop into `missing_season`.
    - Scoped playlist sharing credentials and read-access sharing calls in `emby_groups.py` strictly to manifests that actually contain `playlist` groups, allowing collection-only manifests to validate and sync without playlist credentials or empty `ItemIds` requests.
- **Public Safety Scanning, MCU Movie Ingestion & Emby Grouping**:
  - Added `scripts/public_safety_scan.py` and integrated it into `scripts/validate-plan.sh` to fail closed on real local/DSM paths, private IPs, and high-confidence credentials across tracked and untracked workspace files.
  - Added MCU Infinity Saga movie audit, candidate planning, STRM verification, and approval-gated ingestion (`mcu_movies.py`, `movie_ingest.py`, `emby_movies.py`).
  - Added Emby movie version merging and playlist synchronization (`emby_groups.py`) with dry-run defaults and explicit approval flags.

### Migration Guide (`--channel` -> `--engine`)

- On **MediaVault 3.x**, existing `--channel` commands continue to work unchanged.
- On **Muvyo v4.x (v4.2.3+)**, replace `--channel <name>` with `--engine <name>` (and optionally `--drive-type 115`) in `mv3-resource-search`, `plan-mv3-share-search`, `mv3-share-preview`, `mv3-share-receive-one`, `batch-share-preview`, `batch-pipeline`, and `mcu-movie-ingest-run`.
- Combining `--channel` and `--engine` in the same invocation is rejected immediately (`search_channel_and_engine_mutually_exclusive`). Passing legacy `--channel` against a Muvyo v4 server triggers `legacy_channels_ignored_on_muvyo_v4_use_engines` and blocks automatic selection in share preview/receive to prevent unfiltered results from being treated as filtered.
