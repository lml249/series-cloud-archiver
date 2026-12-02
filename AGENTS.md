<!-- SPECKIT START -->
Read only the material relevant to the current change:

- Scope or acceptance criteria: specs/001-series-cloud-archiver/spec.md
- Architecture or adapter boundaries: specs/001-series-cloud-archiver/plan.md
- Cleanup policy or governance changes: .specify/memory/constitution.md
<!-- SPECKIT END -->

## Cleanup Evidence

Cleanup defaults to dry-run and requires fresh, consistent STRM coverage, Emby completeness, playback probes, qBittorrent seed-age proof (at least 7 days by default), exact deletion scope, and manual approval of that dry-run. Missing, stale, contradictory, or failed evidence blocks deletion. Title matching alone is insufficient. Never use globs or broad directory deletion; keep source inputs read-only until their exact cleanup is separately approved. Transfer approval does not authorize local, cloud, staging, or stale-item deletion.

## Operational Control Rule

When operating on a real media library, use the owning service first:

- MV3 operations, including cloud share search, receive, organize, move/copy, wrong-root repair, and STRM generation, must go through this project's MV3 CLI/API wrappers.
- Cloud drive media directories are only for transfer and STRM generation. Do not scrape cloud media files or leave NFO/JPG/PNG/WebP metadata sidecars beside them; scraping belongs on the STRM-backed library side, and cloud metadata sidecar cleanup must use the project's MV3 sidecar cleanup command. Bare `/series/...` is not STRM-side; require an explicit STRM root such as `/strm`, `.../mv3/strm`, or `cloud-strm`.
- MoviePilot cleanup must go through this project's MP cleanup preview/execute/verify flow so qBittorrent tasks, torrent files, and hlink paths are deleted by MP when possible.
- Emby refresh and stale/local source verification must go through this project's Emby CLI/API wrappers. For migrations, prefer `emby-media-updated` on STRM-side paths; full-library `emby-refresh-verify` is slow and requires explicit approval.
- qBittorrent should be queried through this project for matching, seed-age gates, and `. !qB` audits.
- Embedded subtitle gates are policy-aware. Batch transfer/finalize defaults to `auto`: foreign-language media must have embedded Chinese subtitle streams, while Chinese/Mandarin/Cantonese audio may pass without embedded subtitles and should be recorded as a diagnostic rather than a blocker. Use `required` only when every video must contain embedded Chinese subtitles. Sidecar subtitle files never satisfy this gate.
- Audit staging media streams before organize/STRM generation; a missing probe tool or failed subtitle policy blocks that item and local cleanup. Preserve sidecar subtitles when present, but do not treat them as embedded-stream evidence. Received staging resources are not automatically deleted. The MCU movie ingestion flow uses `required`.
- Keep cloud organize roots and STRM roots distinct; do not append a category twice when MV3 adds it. After organize, verify episode coverage, duplicates, metadata-sidecar absence on the cloud side, and STRM targets before finalize/cleanup.
- Direct shell/file/cloud manipulation is only a fallback after the project or upstream service lacks the needed capability. Add and test the missing capability when it is within scope; otherwise report the gap or use a separately authorized, bounded fallback. Development authorization does not authorize remote writes, commits, pushes, or deployment. Do not directly edit the Emby database.

## Public Safety Path Rule

This is a public repository. Do not add real DSM, local machine, download, hlink, source, STRM, or app deployment paths to `src/`, `tests/`, README examples, or other tracked docs. Use stable placeholders such as `/example-app/...`, `/example-host/...`, `/example-service/...`, `/example-hlink/...`, `/example-source/...`, or `/example-downloads/...`.

New tests and CLI help text must also use these placeholders. Before committing, run `bash scripts/validate-plan.sh`; the public safety scan intentionally fails on real-looking DSM volume paths, user-home paths, mount/download paths, private IPs, pickcodes, tokens, cookies, and other secrets.

For documentation-only work, use scoped static/document checks and `git diff --check`; do not run live-service or media workflows as verification. Use the relevant README section for command details, not a full-document prerequisite.

## Private Spec Kit Routing

On this workstation, when the parent media workspace's [local instruction entry](../codex.md#spec-kit-私有源) exists, use its capability links to the maintained private sources. Use only the matching skill when a Spec Kit artifact or workflow is needed. In a standalone checkout without that local entry, follow this repository's relevant specification and constraints; private workstation routing is not a prerequisite. The ten `.agents/skills/speckit-*` entries are generated copies; do not edit them or their installation manifests. The ineffective project-local override was withdrawn. This workstation's ccs-managed user configuration now disables the ten original copies by exact path; a fresh Codex process confirmed them disabled. No project trust or security setting was relaxed. Use the maintained source rather than their legacy automatic hooks, pre-reading, or commit/deploy workflow. Keep workstation-specific routing and configuration out of public examples. No workflow or extension hook authorizes commits, publication, deployment, or unrelated agent-context rewrites.
