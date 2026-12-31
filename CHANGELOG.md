# Changelog

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/). Benchmark results remain in local reports.

## [Unreleased]

- Redesigned the minimal file catalog and added real PNG thumbnails and bounded hover Quick Look.
- Moved Kensaku comparison into settings, visible only when an installation is detected.
- Added optional native Rust accelerators and bounded query/indexing plans.
- Hardened server lifecycle, vault and preview handling, and reduced redundant index writes.

## [1.0.2] - 2026-12-07

### Added

- Configurable global hotkeys for all four actions, with visible conflict errors.
- Bounded optional Parquet row extraction when `pyarrow` is installed.

### Changed

- Preserve pins, tags and notes when an indexed file is renamed or moved.
- Mark ranked facet totals as estimates when they come from a candidate sample.

### Fixed

- Quoted phrase searches now enforce word order across retrieval channels.
- OFD XML is read under per-member, aggregate and member-count budgets; a bad
  OFD or an exceeded budget does not stop indexing other files.
- Import manifests must declare and hash `index.db`; entry names, hashes and
  archive contents are checked before the existing index can be changed.
- Pass `max_file_bytes` consistently to FB2, MOBI, OFD, WPS and PST extractors;
  these readers no longer load an entire source file before applying the cap.

## [1.0.1] - 2026-12-06

### Security

- All `/api/*` routes now require a per-boot session token for browser
  requests; the token is injected into the served HTML and sent as
  `X-AutoFind-Token` (or `?t=` for `<img>`). `Sec-Fetch-Site` is checked for
  cross-site requests.
- `/api/open` and `/api/reveal` are POST-only. A no-cors `<img src>` GET can no
  longer launch an indexed executable.
- The updater fails closed: no `SHA256SUMS`, an unreachable signature or a
  signature that does not match the pinned key means no update. `%` is checked
  in the **whole** path, not only the file name.
- `vault.key` and `screen-memory.key` are written owner-only from the first
  byte; the screen key is DPAPI-wrapped on Windows.
- Privacy filter extended to mail stores, Thunderbird, Brave/Opera/Vivaldi/
  Yandex, clipboard managers, dotfile credentials, VPN/RDP profiles,
  `Microsoft\Protect`, SQL dumps, 1C and Bitrix. Single `.eml`/`.msg` files
  stay searchable — the store they came from is still refused.

### Changed

- 11 JavaScript tests now run in CI; `package.json`/`package-lock.json` pin
  `playwright-core` for the opt-in browser checks, whose binary and base URL
  are configurable by environment variables.
- CI adds a ruff gate, a mypy ratchet (legacy modules listed in
  `pyproject.toml`), core coverage (67% branch measured, 65% floor), and a clean
  `requirements.txt` install job. The stale `watch` extra and its unused
  `watchdog` hidden import are gone.
- `pyproject` extras and `requirements.txt` are now mirrors of one full
  dependency set, enforced by a test.
- Windows-only desktop tests carry skip markers; `finders` usage rows are
  cleared between tests so top-rank assertions are order-independent.
- README, README.ru and local benchmark reports now point at one
  canonical benchmark; `NIGHT_REPORT.md` is explicitly marked historical.
- `Handler` dispatches GET and POST through `GET_ROUTES`/`POST_ROUTES` tables
  instead of two long if/elif chains; OpenAPI parity tests read those tables
  rather than regexing the source. The 19 server-lifetime globals (job,
  watcher, caches, locks, tokens, readiness, MCP handle) now live in one
  `AppState` exposed as `api.STATE`.
- Dead `core/mft.py` and `core/onboarding.py` removed: the MFT reader never
  produced the full paths its seed API required, so it was unshippable as-is.
  Rationale in `docs/decisions.md` §51.

### Fixed

- Prior release (`0f1bbb4`): zero test warnings, E5 tokenizer restored and
  pinned, MCP `batch` saves 30–53% tokens, DocFetcher/Agent Ransack bookmarks
  imported, cold CLI 2.79 s → 0.62 s, 1M scale (bloom prefilter 956 → 118 ms,
  no 15 s sidecar build), Ed25519-signed release channel.

- The native shell embeds its tray icon and no longer depends on a relative
  `web/icon.ico` path, so tray hiding and all four global hotkeys work when
  the shell is launched from `~/.autofind/bin`.
- First-run onboarding is authoritative on the server side: a stale WebView2
  `localStorage` flag can no longer skip the setup screen on a fresh install.
- A frozen launcher copies the shell to a stable home before spawning it, so
  the resident window and its backend survive the one-file temp directory.
- The CWD-dependent `test_batch_d` fixture now resolves the repository root
  from `__file__`; the full suite passes from any directory.
- A dead worker pool is restarted up to two times: committed work is kept,
  only unprocessed jobs are resubmitted, the reason goes to
  `~/.autofind/index-crash.log`, and the database is checked with
  `PRAGMA integrity_check`.
- The native shell supervises the whole backend process as well: a hard
  `MSVCP140.dll`-style crash is logged and the server is restarted (up to two
  times) instead of leaving the window pointed at a dead port.
- The thin-build experiment (`runtime_bootstrap`, its manifest, spec and
  tests) is removed; the release is a single one-folder package again.

### Added

- `tools/bench_startup.py` measures cold/warm shell startup with isolated
  homes and keeps per-run stderr logs. Native and backend marks are recorded
  in local benchmark reports; the `page-ready` mark needs a normal desktop session.
- Rust startup marks (`init-enter`, `backend-spawned`, `backend-listening`,
  `page-ready`) and a `backend.pid` file for safe per-run cleanup.

## [1.0.0] - 2026-12-04

- First stable cut: v12 schema, SQLite + FTS5/BM25 + vectors with RRF fusion,
  OCR in 66 languages, pywebview launcher with a global hotkey, MCP over stdio
  and HTTP, and encrypted "paranoid mode".

[Unreleased]: https://github.com/stillerDev/autofind/compare/v1.0.2...HEAD
[1.0.2]: https://github.com/stillerDev/autofind/releases/tag/v1.0.2
[1.0.1]: https://github.com/stillerDev/autofind/releases/tag/v1.0.1
[1.0.0]: https://github.com/stillerDev/autofind/releases/tag/v1.0.0
