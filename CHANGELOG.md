# Changelog

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/). Benchmark numbers are quoted from
`BENCH.md`, never duplicated here.

## [Unreleased]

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
- README, README.ru, `BENCH.md` and `docs/CAPTURE_PLAN.md` now point at one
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

## [1.0.0] - 2026-12-04

- First stable cut: v12 schema, SQLite + FTS5/BM25 + vectors with RRF fusion,
  OCR in 66 languages, pywebview launcher with a global hotkey, MCP over stdio
  and HTTP, and encrypted "paranoid mode".

[Unreleased]: https://github.com/stillerDev/autofind/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/stillerDev/autofind/releases/tag/v1.0.0
