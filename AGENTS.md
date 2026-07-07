<!-- SPECKIT START -->
For additional context about technologies to be used, project structure,
shell commands, and other important information, read:

- specs/001-series-cloud-archiver/plan.md
- specs/001-series-cloud-archiver/spec.md
- .specify/memory/constitution.md
<!-- SPECKIT END -->

## Operational Control Rule

When operating on a real media library, use the owning service first:

- MV3 operations, including cloud share search, receive, organize, move/copy, wrong-root repair, and STRM generation, must go through this project's MV3 CLI/API wrappers.
- Cloud drive media directories are only for transfer and STRM generation. Do not scrape cloud media files or leave NFO/JPG/PNG/WebP metadata sidecars beside them; scraping belongs on the STRM-backed library side, and cloud metadata sidecar cleanup must use the project's MV3 sidecar cleanup command. Bare `/series/...` is not STRM-side; require an explicit STRM root such as `/strm`, `.../mv3/strm`, or `cloud-strm`.
- MoviePilot cleanup must go through this project's MP cleanup preview/execute/verify flow so qBittorrent tasks, torrent files, and hlink paths are deleted by MP when possible.
- Emby refresh and stale/local source verification must go through this project's Emby CLI/API wrappers. For migrations, prefer `emby-media-updated` on STRM-side paths; full-library `emby-refresh-verify` is slow and requires explicit approval.
- qBittorrent should be queried through this project for matching, seed-age gates, and `. !qB` audits.
- Embedded subtitle gates are policy-aware. Batch transfer/finalize defaults to `auto`: foreign-language media must have embedded Chinese subtitle streams, while Chinese/Mandarin/Cantonese audio may pass without embedded subtitles and should be recorded as a diagnostic rather than a blocker. Use `required` only when every video must contain embedded Chinese subtitles. Sidecar subtitle files never satisfy this gate.
- Direct shell/file/cloud manipulation is only a fallback after the project or upstream service lacks the needed capability. Prefer adding the missing capability to the project, testing it, committing it, pushing it, and deploying it before using a manual fallback.

## Public Safety Path Rule

This is a public repository. Do not add real DSM, local machine, download, hlink, source, STRM, or app deployment paths to `src/`, `tests/`, README examples, or other tracked docs. Use stable placeholders such as `/example-app/...`, `/example-host/...`, `/example-service/...`, `/example-hlink/...`, `/example-source/...`, or `/example-downloads/...`.

New tests and CLI help text must also use these placeholders. Before committing, run `bash scripts/validate-plan.sh`; the public safety scan intentionally fails on real-looking DSM volume paths, user-home paths, mount/download paths, private IPs, pickcodes, tokens, cookies, and other secrets.
