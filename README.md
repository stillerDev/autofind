**English** | [Русский](README.ru.md)

# AutoFind

**Local hybrid search for files, documents, screenshots and code.**

Find files by name, content, meaning or text in an image, from a Windows desktop window, the command line or an MCP client. The index lives on your computer; no account or cloud search service is required. Model downloads and updates are explicit network operations.

[Download releases](https://github.com/stillerDev/autofind/releases) · [Roadmap](ROADMAP.md) · [Changelog](CHANGELOG.md) · [Architecture decisions](docs/decisions.md)

> Current main: AutoFind Turbo Design, source version 1.0.2. The latest source tree is not necessarily the latest packaged release.

## Highlights

- Hybrid retrieval: fuzzy filename matching, BM25 over content and compact file vectors.
- Dark responsive catalog: real thumbnails, transparent PNGs, recent files and hover Quick Look.
- Local AI access: MCP via stdio/HTTP, optional E5 and CLIP, OCR and visual similarity.
- Incremental indexing: bounded task queues, cancellation and checkpoints, content-hash deduplication and fewer redundant SQLite/WAL writes.
- Private by design: local storage, configurable exclusions, encryption at rest and optional passphrase vault.
- Native acceleration: optional Rust fuzzy/hash kernels, a Rust character-mask extension and C text reader; Python fallbacks remain available.

## What you get

One index, one loopback HTTP server (`127.0.0.1:8765`) and two interfaces:

- **Minimal menu** (`web/minimal.html`) — what the native window opens by default:
  a search field, quick filters (all / documents / images / screenshots), a details
  panel, a settings screen, and a first-run setup with language chips, a Kensaku
  import and folder pickers.
- **Classic** (`web/index.html`) — the full interface: query chips, a calendar,
  Quick Look, tags, notes, collections, a duplicates report, screen memory, a
  wallpaper editor and a seven-tab side panel.


### What's new in Turbo Design

| Area | Current behavior |
|---|---|
| Catalog | Dark minimal interface with responsive inset-corner tiles and actual image previews. |
| Quick Look | Hover a file to see image or indexed text. Unsupported, missing, locked or privacy-filtered files report the reason instead of leaking raw content. |
| PNG | Alpha-preserving thumbnails (normally 320 px) and hover previews (up to 960 px). File identity checks and decode limits protect the raw fallback. |
| Kensaku | Comparison has moved into Settings. Hidden if no verified installation is found; disabled if the CLI has no usable index. [How it works](docs/compare-mode.md). |
| Search | Word order in quoted phrases, strict content/negative filters, scoped candidate retrieval, grouping and pagination safeguards. Evidence-first query plan is opt-in. |
| Indexing | Bounded streaming pipeline, recovery checkpoints, prepared date receipts, no-op writer opening, optional generation batching and WAL checkpoint policy. |
| Reliability | Profile-owned server lifecycle, cooperative cancellation, metadata preservation on recognised renames and authenticated vault/cache handling. |

Experimental profiles are not unconditional speed or memory guarantees. Normal startup uses compatible defaults.

| Area | State | What is inside |
|---|---|---|
| Text documents | works | PDF, DOCX, PPTX, XLSX, EPUB, ODT/ODS/ODP, RTF, TXT/MD, FB2, source code: built-in extractors with zip-bomb and XML budgets. PyMuPDF and python-docx are optional and improve PDF and DOCX |
| Mail | works | `.eml`, `.mbox`, Outlook `.msg` (needs `extract-msg`): sender, subject, body |
| Archives | works | zip, tar, tgz, gz, bz2, xz: text members are listed and extracted (up to 400 entries, 2 MB each) |
| Scanned PDFs | works | pages are rendered and go through the screenshot OCR chain; `[Scanned PDF: image only]` keeps the file indexed |
| CSV/TSV | works | first 200 data rows as `column = "value"` plus a column summary |
| Parquet | optional | bounded row extraction when `pyarrow` is installed |
| Screenshots: OCR | works | two passes: Windows language packs and Tesseract first, RapidOCR and Indra when the first pass cannot read the image; 66 languages with all models on disk |
| Screenshots: visual similarity | works | 228-dim layout/colour descriptor + perceptual-hash gate |
| Search | works | fuzzy names + BM25 + file vectors, fused with RRF, then bonuses and penalties |
| Name search | works | in-memory name index with a 63-bit character bloom |
| Vectors | works | one binary vector per file (48 bytes at 384 dimensions), scored through lookup tables |
| Result grouping | works | versions, identical copies and screenshot bursts, expandable |
| Query language | works | `type:`, `ext:`, `in:`, `modified:`, `size:`, `re:`, `tag:`, `sym:`, … |
| Natural language | works | deterministic RU/EN intent compiler with removable chips |
| Agent access | works | MCP over stdio and HTTP: 19 tools, 3 prompts, 3 resources (1 guide + 2 templates) |
| Live updates | works | `ReadDirectoryChangesW` watcher with a periodic full resync; polling as the fallback |
| Quality measurement | works | `eval` with Recall@k, MRR, ablation |
| Privacy filter | works | 11 switchable categories + `.gitignore`-style ignore files, `privacy purge` |
| Encryption at rest | works | `autofind seal`: AES-256-GCM over stored texts, OCR text, thumbnails and symbol bodies; optional passphrase vault |
| App | works | native WebView2 window (Rust shell) with a pywebview fallback, tray, global hotkeys, autostart entry |
| Interface | works | English, Russian and Chinese |
| Personal layer | works | pins, saved searches, dictionary, tags, notes, collections — and `import kensaku` |
| Code definitions | works | `sym:` over nine language families, no tree-sitter |

The text embedder is lexical by default (`hashing-384`: words and character
4-grams). `multilingual-e5-small` and a distilled `static-e5` table are optional
upgrades and have to be selected explicitly (see [Embedders](#embedders)); CLIP
ViT-B/32 adds text-to-image search. Until they are in place the interface says so
instead of pretending.

## Quick start

Windows 10/11 and Python 3.11 or newer (the project is developed on 3.13).
Use the [release page](https://github.com/stillerDev/autofind/releases) for packaged builds. To run the latest source:

```powershell
git clone https://github.com/stillerDev/autofind.git
cd autofind
python -m pip install -r requirements.txt
```

```bat
AutoFind.bat
```

If `shell-app\target\release\autofind-shell.exe` has been built, the script starts
it — or raises the window that is already running. Otherwise it finds `python` or
`py -3`, installs `requirements.txt` on the first run, and opens the window through
`run.py`.

```bash
python run.py                            # the app window
python run.py --browser                  # the same UI in a browser tab
python run.py --no-browser --port 9000   # the server alone
```

`run.py` with a subcommand behaves exactly like `autofind`, so the same file works
as a double-click target, as an MCP entry point and as a CLI.

Launcher flags: `--port`, `--db`, `--hotkey`, `--no-hotkey`, `--no-tray`,
`--hidden`, `--windowed`, `--wait`, `--debug`. The native shell receives the
window, tray, hotkey, database and debug choices through its environment;
`--browser`, `--no-browser` and `--wait` decide which host starts and whether
the launcher waits for it. The pywebview window gets the same window and hotkey
settings directly.

### Turbo development profiles

| Launcher | Use |
|---|---|
| `AutoFind.bat` | Regular application and normal profile. |
| `AutoFind-Turbo-Design.cmd` | Balanced experimental profile: Rust fuzzy/hashing, scoped names, content recall and bounded query plan. |
| `AutoFind-Turbo-Design-Max.cmd` | Additional experimental RAM filter, header slicing, weighted batches, generation clock/batching and connection-local WAL tuning. |
| `AutoFind-RND-RAM.cmd` | W128 low-memory research profile with bounded OCR, compact native scanner and fused fuzzy search. Opens the regular window. |
| `AutoFind-RND-Background-RAM.cmd` | Explicit hidden/tray profile; defers eligible rank-cache warmup. |
| `AutoFind-RND-Speed.cmd` | Experimental speed profile with native listing and fuzzy search. |
| `AutoFind-RND-SQLite.cmd` | Optional app-local SQLite 3.55.0 in a separate test profile. |

Both Turbo scripts use port 18981, a separate `.qa-user-home` profile and no tray or global hotkey. Close one before opening the other. They do not reuse the normal index; compare quality, latency, memory and writes on the same corpus before choosing Max.

The RAM launcher uses port 18982 and a separate `.qa-rnd-user-home` profile. The CJK batch option is off in other launchers. In a Windows CPU run on a mixed 4400×3400 screenshot, peak working set fell from 1710.2 to 578.6 MiB (−66%); persisted OCR text, thumbnail, hashes, chunk spans and vectors matched. This is a workload-specific result, not a general process-memory cap or a guarantee for other model/runtime builds. The historical W112 verification run passed 2,460 Python tests, 312 JavaScript tests, 1,445 RAM-profile tests and 39 native checks.

### W128 research update

Verification: 2,791 Python tests passed (3 skipped), 317 JavaScript tests passed, 81 focused regressions passed, and 16 SQLite 3.55.0 focused tests passed. Ruff and mypy are clean.

- On a synthetic 20,480-file flat directory, the Rust scanner's native enumeration improved from 22.36 to 7.79 ms; the complete scan improved 15.3%, first indexing 7.3%, and repeat indexing 9.0%. The ordered metadata, persisted index and checked search payloads matched.
- Exact ASCII fuzzy search on 100,000 mapped names improved from 17.15 to 6.06 ms over HTTP on a dense query; traced temporary scorer allocations fell from 7.06 MB to 4.65 KB. Requires `AUTOFIND_NATIVE_FUZZY=1` and `AUTOFIND_FUSED_FUZZY_MASK=1`; enabled in explicit R&D launchers, with canonical fallback.
- The separate hidden RAM launcher reduced whole process-tree working set from 91.65 to 78.18 MiB (100,000 synthetic names). The first MCP search cost about 96 ms more; repeated searches were effectively unchanged. The open WebView window still used about 450 MiB. No global memory cap is claimed.
- Vault mode, content and full-text index now commit together, and restore rejects a database path that does not match the selected profile before altering files. Default UI and existing index schema are unchanged.
- See [ROADMAP](ROADMAP.md) and [scanner](docs/decisions/native-scanner-basic.md), [fuzzy](native/fuzzy/README.md), [hidden warmup](docs/decisions/defer-hidden-prewarm.md) for reproducible measurements and limitations. The ephemeral file-vector mapping prototype was rejected because working set did not improve and search was slower.

### Building from source

Use `python -m pip install .` with a Rust toolchain to install the Python package and its Rust extension. The native window needs Windows MSVC. Optional build steps:

```bat
cd shell-app && cargo build --release    rem the native window (needs an MSVC Rust toolchain)
cd ..
python native\build_native.py            rem optional C hot path for text reading
pyinstaller AutoFind.spec                rem one-folder build into dist\AutoFind\
```

WebView2 Runtime (it ships with Edge) is needed for either window host; without it
`run.py` opens a browser tab instead.

Per-user packaging lives in `packaging/`: `install-user.ps1` /
`uninstall-user.ps1` install to `%LOCALAPPDATA%\Programs\AutoFind` without admin
rights, and `packaging/scoop/autofind.json` is the Scoop manifest template for
the `tools/make_release.py` archives (fill `hash` from `SHA256SUMS` when
publishing).

Releases are signed in two layers — see `docs/RELEASE.md`. `make_release.py`
signs `SHA256SUMS` with an Ed25519 release key, the updater refuses a checksum
file whose signature does not match the key pinned in the build, and
`tools/sign_windows.py` adds the Authenticode signature when a code-signing
certificate exists (it cannot create trust without one).

`Ctrl+Alt+Space` shows the window from anywhere, closing it hides it in the tray,
and launching it a second time raises the window that is already running instead of
starting a rival copy.

To make it permanent — start with Windows, in the tray, no console window:

```bash
autofind install               # autostart entry + desktop and Start Menu shortcuts
autofind autostart status      # what the login entry points at
autofind autostart off         # undo it
```

The login entry is one value under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`,
so it also appears in Task Manager → Startup where it can be switched off like any
other program. It runs `pythonw.exe run.py --hidden`, not `python.exe`: the console
window is the difference between an app and a script. The native shell honours
`--hidden`, `--windowed`, `--no-tray`, `--hotkey`/`--no-hotkey`, `--db` and
`--debug` too.

The first-run setup and the classic **Index** tab list the folders worth indexing
on a fresh install — Documents, Downloads, Desktop, Screenshots — one click indexes
them and progress is live.

Command line:

```bash
python -m core.cli index ~/Documents ~/Downloads ~/Pictures/Screenshots
python -m core.cli index ~/Documents --embedder e5        # semantic text vectors
python -m core.cli watch ~/Documents ~/Downloads          # keep the index in sync
python -m core.cli search "неверный пароль при входе"
python -m core.cli search "cannot find module" --local
python -m core.cli search "скриншоты за прошлую неделю"   # natural language
python -m core.cli search 're:"TODO|FIXME" ext:py'        # query grammar
python -m core.cli search "смета" --sort newest -n 20 --offset 20
python -m core.cli mcp                                     # MCP server for AI agents
python -m core.cli cheat                                   # print the grammar
python -m core.cli eval tests/queries/labels_demo.json --ablate --verbose
python -m core.cli doctor                                  # environment + bundle budget
python -m core.cli privacy                                 # what the filter would skip
python -m core.cli privacy purge                           # drop it from the index
python -m core.cli stats
```

Evaluation expected paths match complete path components. A final label with a dot is an exact filename (e.g. `report.docx` does not match `report.docx.bak`); an extensionless label may match a filename stem.

### Command reference

Main command families (run `autofind --help` for the current full list). Global flags go before the subcommand: `--db PATH`,
`--vector-backend {pack,sqlite-vec,blob}`.

| Command | What it does |
|---|---|
| `index ROOTS…` | build or update the index (`--prune`, `--embedder auto\|e5\|static\|hashing`, `--workers N`, `--no-ocr`, `--allow-sensitive`, `--quiet`) |
| `search QUERY…` | hybrid search (`-n/--limit`, `--offset`, `--candidates N`, `--kind text\|code\|pdf\|docx\|image`, `--sort best\|newest\|oldest\|largest\|name`, `--files`, `--json`, `--embedder`, `--local`) |
| `watch ROOTS…` | keep the index in sync until Ctrl+C (`--interval`, `--settle`, `--allow-sensitive`) |
| `serve` | the UI in a browser (`--port`, `--no-browser`) |
| `app` | the window (`--port`, `--hotkey`, `--no-hotkey`, `--no-tray`, `--hidden`, `--windowed`, `--browser`, `--debug`) |
| `mcp`, `connect` | MCP server over stdio; register it in a client config |
| `doctor`, `stats`, `cheat` | environment report; index counters (`--verbose` adds the schema and the sidecars); the query grammar |
| `privacy [scan\|purge]` | show, or drop, sensitive files from the index |
| `eval LABELS` | Recall@k and MRR on a labelled set (`-n`, `--ablate`, `--json`) |
| `open`, `pin-top`, `pin`, `pins`, `saved`, `alias` | open or pin the top hit; pins, saved searches, the dictionary |
| `tag`, `note` | tags and notes on a file (`--off` removes) |
| `sym NAME` | definitions in code (`-n`, `--json`) |
| `import [SOURCE] [PATH]` | import from other tools: `kensaku`, `list`, `everything`, `recoll`, `anytxt`, `listary`, `copernic`, `docfetcher`, `agentransack`, `auto` (`--write`, `--json`) |
| `export QUERY`, `share QUERY` | results as CSV/JSON/Markdown; Markdown to the clipboard |
| `big`, `stale`, `dupes`, `dead`, `top` | questions to the index (`--limit`, `--json`) |
| `verify`, `compact` | index against the disk (`--prune`); checkpoint and `VACUUM`; `compact --deep` also merges FTS segments/tombstones (extra writes, run with AutoFind closed) |
| `backup`, `restore` | a ZIP archive of the index (`--to DIR`, `--from ZIP`) |
| `seal [on\|off\|status]`, `vault {status\|passphrase}` | encryption at rest; its key and passphrase |
| `screen [status\|now\|search\|erase]` | screen memory: capture, search, erase |
| `model [download\|status]`, `ocr [languages\|download\|read]`, `clip` | model packs, OCR models, CLIP weights |
| `install`, `uninstall`, `autostart`, `shortcut` | autostart, shortcuts, removal |
| `register-url` | register the `autofind://` handler; `run.py --url` opens the query |
| `update`, `changelog` | release channel |
| `config`, `watch-status` | `settings.json` / `window.json` preferences; watcher state |

## Query language and natural language

Two ways to say the same thing. Explicit grammar is authoritative — if the query
already contains a `key:value`, the intent compiler leaves it alone.

| Syntax | Meaning |
|---|---|
| `type:pdf` | category (`image`, `doc`, `text`, `code`, `pdf`, `docx`, `epub`, `rtf`, `odt`, `pptx`, `xlsx`, `email`, `archive`, `sheet`, `presentation`, `video`, `audio`) or an extension |
| `ext:rs` | exact extension |
| `in:"C:\Docs"` | only inside this folder (Windows paths keep their backslashes; no trailing slash) |
| `modified:<7d` | changed within a window: `1h`, `7d`, `30d`, `7d..30d` |
| `modified:2026-01-10` | fixed local calendar day; `modified:>=2026-01-10` means on/after, `modified:<2026-01-10` means before. Absolute dates do not drift in saved searches. |
| `size:>2mb` | `>`, `<` or `1mb..10mb`; repeated size filters intersect (e.g. `size:>=5mb size:<10mb`). |
| `type:docs` | Documents toolbar category (text, code, PDF, DOCX, presentations, spreadsheets, EPUB, ODT, RTF); singular `type:doc` remains PDF, DOCX and text. |
| `lang:python` | language family of the extension (`rust`, `python`, `javascript`, `typescript`, `go`, `java`, `kotlin`, `c`, `cpp`, `csharp`, `ruby`, `php`, `shell`, `sql`, `html`, `css`, `swift`, `lua`, `vue`, `svelte`, `json`, `yaml`, `toml`, `markdown`) |
| `name:config` / `content:timeout` | match the filename / the contents only |
| `sym:parse_query` | a definition in code — function, class, struct, type, method |
| `re:"TODO\|FIXME"` | regular expression over content (256 characters at most, bounded scan) |
| `ocr:invoice` | text inside a screenshot |
| `from:anna` / `subject:отчёт` | mail sender / subject |
| `tag:работа` / `collection:"name"` | a user tag / a collection |
| `-node_modules` | exclude a path fragment and any file whose text contains it; `-key:value` negates a filter |
| `"exact phrase"` | words must occur in order (word-prefix matching) |
| `mode:exhaustive` | every match across the whole index, free text included, unranked — the widest pool instead of the top-k |
| `sort:newest` | `newest`, `oldest`, `largest`, `name`, `best` |

The selected category in the search bar further narrows explicit type terms in the query. Multiple explicit type terms still act as alternatives.

Plain phrasing is compiled into the same grammar, locally, with no model:

| You type | It becomes |
|---|---|
| `скриншоты за прошлую неделю` | `modified:<7d type:image` |
| `самые большие файлы` | sort by size |
| `3 дня назад ошибка` | `ошибка modified:3d..4d` |
| `вчерашние документы` | `type:doc modified:1d..2d` |
| `big files` | `size:>100mb` |

Time windows count back from the moment of the query: "last week" means the last
seven days, "yesterday" the 24 hours before that.

Every inference comes back as a chip above the results; clicking the chip removes
the words that produced it and re-runs. Nothing is rewritten silently, and an
unrecognised phrase is searched literally.

## Agents (MCP)

```bash
python -m core.cli mcp        # JSON-RPC 2.0 over stdio
python -m core.cli connect    # write the client config for you
```

Tools: `guide` (what this index holds and how to query it), `search` (five
hits per page, cursor for the rest), `answer` (one call from question to a
source line), `batch` (up to five questions), `filter_results`, `read_snippet`
(bounded window), `read_matches` (only the lines that match a query), `read_symbol`
(a function body, not the file), `file_outline` (definitions with line numbers),
`project_map` (folders and counts, not `ls -R`), `find_symbol`, `index_state`,
`regex_search`, `similar_images`, `summarize_recent`. Two tools act: `open` opens
an indexed file with its default program but refuses executables and shortcuts
(`.exe`, `.bat`, `.cmd`, `.ps1`, `.vbs`, `.lnk`, `.url`, `.jar` and the rest of
that family), and `tag` sets a tag — both only on paths already in the index.
(`index_status` and `find_similar_image` are aliases.)

Every tool carries MCP `annotations` (`readOnlyHint` on all but `open` and
`tag`), so a client can auto-approve a search instead of asking the user
before each one. A failure is a signpost, not a wall: a path that is not in the
index is answered with the file that is (`app2.py` → `app.py`), a name
that is not a definition points at `search`, a name defined in several files
lists the others as `also_in`, and a page with no hits says which filter to
drop.

Every answer is bounded because the model pays for it by the token: a hit is
`{path, modified, snippet}` (or `{file, modified, snippet}` with
`short_paths:true` plus a one-time `files` map), the snippet appears only when
the query matched inside the file, and repeated boilerplate is shown once with
`same_as` pointing at the first hit on the page. `max_chars` refuses to dump a
long answer and asks for a narrower question. `answer` collapses search and
read into one call; `project_map ... brief:true` names 3-5 definitions instead
of listing files. `find_symbol` plus `read_symbol` remains the pair for code.

Clients that support MCP prompts show three slash commands:

| Command | What it does |
|---|---|
| `/find what:...` | Scripts guide → search → matching lines/one definition instead of shell grep |
| `/explain-file path:...` | Outline first, then only the definitions that matter |
| `/project-brief path:...` | Brief map with 3-5 main definitions and where they live, under 200 words |

The same facts are available as resources, attachable as context with no tool
call: `autofind://guide`, `autofind://map/<path>` and
`autofind://outline/<path>` (percent-encode the path). Protocol versions
`2024-11-05`, `2025-03-26` and `2025-06-18` are accepted.

Two transports, because the right one depends on the client:

| Transport | Endpoint | When |
|---|---|---|
| stdio | `autofind mcp` | Claude Desktop, Cursor — the client owns the process |
| HTTP | `POST http://127.0.0.1:8765/mcp` | sandboxed agents, remote tools, no process to spawn |

`autofind connect` writes the entry into `claude_desktop_config.json`,
`~/.cursor/mcp.json` or the VS Code `mcp.json`, merging with the servers already
there and keeping a `.bak` of the file it changed. `--transport http` writes the
URL form instead, with a bearer token generated once into
`~/.autofind/mcp_token`. `--write` is required to actually touch a file; without
it the command prints the diff, which is what you want the first time.

```bash
autofind connect                      # show what would change, all clients found
autofind connect cursor --write       # edit one client
autofind connect --transport http --write
autofind connect print                # paste-ready JSON
```

The HTTP API itself is described by the server at `/api/openapi.json`
(OpenAPI 3.0.3: 52 GET and 41 POST routes).

## How it works

```
files ──► extractors ──┐
                       ├──► chunker ──► text embedder ──► one vector per file
screenshots ──► OCR ───┘                                 │
screenshots ──► visual descriptor ───────────────────────┤
                                                         ▼
                     BM25 (in-memory, mmap sidecar) + FTS5 ──► index.db
                                                         │
                        fuzzy names ─┐                   │
                                      ├─► RRF ──────────┘
                        file vectors ─┘
```

Screenshots land in the same `chunks` table as documents, so one query returns
a PDF and a screenshot side by side. Each screenshot also gets a thumbnail and
a visual vector, which powers "similar screenshots" in the UI.

**"Similar" is filtered, not padded.** The layout cosine only nominates
candidates; a candidate is returned when it is within 8 bits of the source's
63-bit perceptual hash or scores at least 0.99 on the cosine. The descriptor is
non-negative, so unrelated screenshots still score ~0.9 and the nearest twelve
always existed whether or not any of them resembled the source. A click
returns the genuine matches and says "no similar images" when there are none,
rather than filling the modal with whatever ranked highest.

**Three channels, one ranking.** Fuzzy name matching (a 63-bit character bloom
rejects most of the corpus before the scorer runs, so `rdme` finds `README.md`),
BM25 over chunk text, and the file-vector channel. The fused score is
normalised to `[0, 1]` and then adjusted: name substring +0.20, name prefix
+0.15 on top, all query words in the name +0.24, smooth recency
`0.10·e^(−age/7d)`, frecency `0.08·log1p(opens)·e^(−last/14d)` from
files you actually opened, a pin +0.12, and a depth penalty bounded at −0.10 so a
file twelve folders deep cannot win on path shape alone. Results are **per file**,
not per chunk: a document matching three times is one row with its best snippet.
The vector channel weighs 0.3 with the lexical embedder and 1.0 with a semantic one.

**Architecture and durability.** The server owns its profile lock and admitted requests until work drains. The index pipeline separates scanning, extraction, preparation and transactional persistence; a bounded heavy-task queue avoids collecting every pending document in memory. Document-date receipts and unchanged-content identity checks eliminate redundant work. A scoped query can apply metadata constraints before lexical/vector retrieval; cache-generation and batching options preserve transactional visibility and are off by default. See [architecture decisions](docs/decisions.md) and [roadmap](ROADMAP.md).

**Storage.** One SQLite database in WAL mode, schema v12. `dirs` + `file_rows` with
a `files` view over them; `file_texts` (the text of a document stored once per
content hash, zlib-compressed); `chunks` and the FTS5 table `chunks_fts`;
`file_vectors`; `images`; `usage`, `recent_searches`, `meta`; and the personal
layer `pins`, `saved`, `aliases`, `tags`, `notes`, `collections`, `symbols`.
BM25 postings live in memory, backed by `.pos.npy` / `.tfs.npy` / `.meta.npz`
sidecars next to the database. Limit: files up to 20 MB are read by default;
`index-rules.json` raises or lowers that per root, up to 1024 MB.

**Indexing is incremental.** Unchanged files are skipped by size+mtime, a file
saved again with the same content is recognised by sha256. Screenshots are
deduplicated by sha256 before OCR runs. `.gitignore`, `.cursorignore` and
`.autofindignore` are honoured during the walk, so build output a repository
already ignores never reaches the index. On top of that, directories with these
names are never walked, on any depth: `.git`, `.hg`, `.svn`, `.venv`, `venv`,
`env`, `node_modules`, `__pycache__`, `.mypy_cache`, `.pytest_cache`,
`.ruff_cache`, `target`, `dist`, `build`, `.idea`, `.vscode`, `$RECYCLE.BIN`,
`System Volume Information`, `AppData`, `.cache`. That list is a default, not a
law: `autofind config excluded_dirs '["node_modules"]'` replaces it, and an
empty array crawls everything.

**Live updates** (`watch`) use `ReadDirectoryChangesW` on Windows — one thread per
root — and resync with a full walk every 60 seconds or more; polling every
`watch_interval` (2 s) is the fallback when the notification handle cannot be
opened. A file is read only after it has been quiet for `watch_settle` (1 s), so
a document being saved is indexed once at the end. On start the watcher also
drops index entries under its roots whose files no longer exist — otherwise a
file deleted while the app was closed would stay searchable forever.

## The app

Two window hosts share the same local HTML and loopback API. The Rust shell starts or reuses the backend; the Python fallback can host the server itself. One active backend owns a profile and its index.

**Native shell** (`shell-app/src/main.rs`, Rust + tao + wry + WebView2). A
frameless 920×720 window (minimum 720×560) that loads `/minimal.html`. If the port
is not answering yet, the shell starts the backend itself —
`python -m core.server_cli serve --no-browser --port N`, or `AutoFind.exe serve …` in the
frozen build — and waits up to 15 seconds for it. A tray icon with a menu (open,
minimize, quit) unless `--no-tray`; ✕ and Alt+F4 hide the window to the tray and
show a small "still in the tray" card. Four global hotkeys can be configured in Settings; registration conflicts are reported. Defaults:

| Hotkey | Action |
|---|---|
| `Ctrl+Alt+Space` | show / hide the window |
| `Ctrl+Alt+P` | a small launcher palette next to the tray |
| `Ctrl+Alt+S` | screenshot of the whole screen into `~/.autofind/screenshots/` |
| `Ctrl+Alt+T` | always on top |

A second launch writes `~/.autofind/shell-show.flag` and the running shell raises
its window. Geometry lives in `~/.autofind/window.txt`.

**pywebview fallback** (`core/app.py`). Used when the shell binary is absent and
with `run.py --windowed`. The system's own WebView2 through pywebview, so nothing
is bundled and the CSS renders as in a browser.

- **No title bar.** The window is frameless and sized to the desktop *work area*,
  so it stops above the taskbar; a ✕ in the header is wired to the pywebview
  bridge (`js_api`). `--windowed` brings the frame, the saved geometry and a
  resizable edge back.
- **Close means hide.** The window goes to the tray; the index and the server
  stay warm. Quitting is explicit, in the tray menu. If the tray and the hotkey
  both failed to start, closing really closes.
- **A global hotkey** shows and hides it from anywhere: `--hotkey` sets the chord,
  `--no-hotkey` removes it; the default is `Ctrl+Alt+Space`.
- **A second launch raises the first.** The running app writes its port to
  `~/.autofind/app.port` and answers `POST /api/focus`; the new process asks and
  exits. An instance lock (`msvcrt.locking`, released by the OS on crash) is what
  stops two windows with two ports in the first place.
- **The window remembers.** Size, position and maximised state live in
  `~/.autofind/window.json`. Borderless mode ignores the file: its size is the
  work area, not a preference.
- **Dark title bar and the app icon** via `DwmSetWindowAttribute` and
  `WM_SETICON`, for the `--windowed` case.

`tools/make_icon.py` draws `web/icon.png` and `web/icon.ico` (16–256 px), so the
icon is reproducible instead of a binary nobody can regenerate.

### Keys inside the classic interface

`~/.autofind/hotkeys.json` binds twelve actions; the defaults:

| Action | Key | Action | Key |
|---|---|---|---|
| focus the search field | `/` | open | `Enter` |
| search | `Ctrl+K` | reveal in folder | `Shift+Enter` |
| settings | `Ctrl+,` | next / previous result | `↓` / `↑` |
| side panel | `Ctrl+Shift+I` | select | `X` |
| duplicates | `Ctrl+Shift+D` | export | `Ctrl+Shift+E` |
| preview | `Space` | | |

`Ctrl+Shift+1…9` runs a saved search; `Ctrl+Shift+C` copies the path of the
selected result.

## The interface

The minimal catalog uses dark cards, responsive columns, actual thumbnails and hover previews. The gear opens Settings; Kensaku comparison is listed there only after a verified local installation is detected. The classic layout retains richer filters, the personal layer and detailed panels.

**The index is a drawer, not a column.** It opens over the results from one
button in the header, with a scrim that is also a close button, and closing it
never reflows the list you were reading. Everything the old column held is still
there — counts, roots, watch state, privacy, encryption, search, keys, appearance.

**Results arrive one at a time.** A new result list fades and lifts each card in
38 ms steps, capped at the thirteenth, instead of flashing a fully formed page;
`prefers-reduced-motion` turns the cascade off. The duplicates report is memoised
per index stamp, so reopening it is instant.

**Three languages, shared translations.** `web/i18n.js` contains English, Russian and Chinese dictionaries. HTML uses `data-i18n`; the classic JavaScript is split into settings, filters, preview, search and user-data modules. The default language follows the system; `autofind.lang` remembers the selection. Translation tests check dictionary and markup consistency.

Russian needs three plural forms and English two; the rule lives next to the
strings. `3 snapshots` and `3 снимка` come from the same call.

The date filter is the same story in a smaller box. A native `<input type="date">`
draws its ghost text and opens its picker in the *OS* locale and cannot be told
otherwise from script. So the calendar is ours — rounded, grey, Monday-first,
with today as a ring and the chosen day as a filled cell — and its month and
weekday names come out of the same dictionary as everything else.

Settings exposes appearance, indexing, hotkeys, privacy, status and version information in both interfaces. The classic interface retains its wallpaper and theme controls; the minimal catalog uses the redesigned dark surfaces.

### The background is the theme

A dark interface next to a photograph is usually a black rectangle with a photo
behind it. Here the picture *is* the palette: most surfaces are
`hsl(var(--hue) var(--sat) …)`, the picker sets two numbers, and the panels,
borders, chips and hover states follow. Pick the brown wall and the borders go
warm; pick the ocean and they go teal. The accent colours (primary, accent, red,
teal) are fixed and do not follow the hue.

Once a picture is yours, you rarely want the whole of it. The custom tile opens
two more controls, hidden for the gradients: **Position** (top / center / bottom)
anchors the edge the crop pins to, and **Zoom** (±) pushes in or pulls back.
Both are CSS only — `background-position` and a `transform: scale()` on the wall
layer — so the change is instant and survives reload. The hue is still read from
the whole image, not the cropped slice.

That means a picture you supply has to answer one question: what colour is it?
An RGB average cannot answer it — the mean of a sunset is grey, because the
orange and the blue cancel out. The measurement is a **circular mean of hues**,
weighted by saturation and ignoring the washed-out pixels:

```js
sum += saturation * sin(hue);   // hues are angles, so they add as vectors
cos += saturation * cos(hue);
hue = atan2(sum, cos);
```

Two smaller decisions come out of the same idea.

**The wallpaper is a file, not a `localStorage` entry.** A 4 MB photo in browser
storage is a quota error waiting for the wrong day, and it would die with a
cache clear. It is written to `~/.autofind/background.<ext>` next to the index —
so it survives, it travels with a backup of the config directory, and the server
offers it back as `GET /api/background`. Only one is kept at a time: a new PNG
deletes the old JPG.

**The first frame is already the right colour.** `app.js` runs at the end of the
body, which is one paint too late: the window would flash the default forest
background and then jump to yours. A twenty-line script in `<head>` reads the
stored choice and sets `--wall`, `--hue`, `--sat`, `--wall-pos` and `--wall-scale`
on the root element before anything is rendered; the server's Content Security
Policy allows exactly that script by its SHA-256. `tests/test_theme.py` checks
that the script is in the head and that it reads the same storage key `app.js`
writes.

## What you bring with you

Nobody switches search app because of the search. They stay where they are
because of the twenty files they pinned, the four queries they run every week,
and the ten words they taught it. Those are the expensive things, and leaving
them behind is the reason a better search engine loses to a worse one.

So they are part of the product, not an afterthought:

**Pins.** One star on any result, and the file sits on the empty screen from
then on. A pin is a bonus in the ranking, not a filter: it lifts a file by 0.12
— more than recency (0.10), less than a name match (0.15) — so pinning a
screenshot does not hide the document you were actually looking for.

**Saved searches.** The bookmark inside the search box stores the query as
typed, including its filters. Saving the same query twice renames it instead of
duplicating it, and the list is ordered by how often you actually run it.

**The dictionary.** `cv → резюме` in Settings, and from then on typing `cv`
searches for `резюме` as well. Expansion is whole-word and case-insensitive and
does not fire right inside a `key:value` pair — `type:cv` still means `.cv`
files — and it is capped at eight replacements. What fired is shown as a chip
above the results, next to the ones the intent compiler produced.

**Tags, notes and collections.** A tag or a note on any file, bulk tagging from
the selection bar, collections that gather files by hand or by drag-and-drop,
queryable with `tag:`, `collection:`.

**Definitions.** `sym:parse_query` answers with the definition rather than the
file: exact name first, then prefix, then substring, and the row says
`function parse_query · line 214` with the source line under it. Nine language
families are recognised by pattern — Python, JS/TS, Rust, Go, Java/Kotlin,
Ruby, PHP, shell, SQL — because a dependency-free extractor that is right about
most definitions beats a tree-sitter build that costs 40 MB and a compile step
on Windows. Lines that start with a comment marker are skipped, so
`# def not_real():` is not a hit.

All of it lives in the same SQLite file as the index. That means it travels with
a backup, any SQLite client can read it, and it never leaves the machine — which
is also what makes the migration a copy rather than a retyping:

```bash
autofind import kensaku              # find the config, show what would move
autofind import kensaku --write      # copy pins, saved searches, dictionary
autofind import kensaku "C:\Users\you\AppData\Roaming\kensaku"
```

The reader does not assume a schema. kensaku is a Tauri app, so its store is one
of a handful of known places and one of two shapes, JSON or SQLite; the reader
walks whatever it finds and recognises pins, queries and aliases by name. A pin
whose file is not in the index is reported by path rather than silently dropped.

Other tools become indexing rules:

```bash
autofind import list export.efu --write   # an Everything .efu export or a plain list: seed names
autofind import everything ~/.config/Everything/Everything.ini --write
autofind import recoll ~/.recoll/recoll.conf --write
autofind import auto <config-file>   # lift folder paths out of any text config
```

`--write` is required; without it the command only reports.

The same things are on the command line, for scripts and for a machine where the
window is not open:

```bash
autofind pin "C:\Docs\contract.pdf"   # --off to unpin
autofind pins
autofind saved "type:pdf invoices" --label "Invoices"
autofind alias cv "резюме"
autofind sym parse_query -n 5
```

## Scaling past 100k files

Three components use designs intended to scale to large indexes:

### Names live in memory, not in SQLite

`core/nameindex.py`. Every name, path and kind is loaded once into flat arrays
with a 63-bit character bloom, and the bloom prefilter is one vectorised AND over
the whole corpus. Literal-substring queries are answered by a single C-level
regex scan over a NUL-joined byte buffer, scored in numpy — so the cost tracks
the number of hits, not the size of the index. For corpora above 200,000 files, SQL is used when no name-index sidecar exists,
rather than building one at query time.

### One vector per file, not a matrix

Documents are represented by one binary vector each — the sign of every
dimension of the document's mean chunk vector, 48 bytes at 384 dimensions —
scored against the query through 256-entry lookup tables. There is no matrix to
stack at startup and nothing to memory-map: a cold process reads none of it
until a text query asks. `--vector-backend sqlite-vec` additionally mirrors the
image vectors into a `vec0` table; the values `pack` and `blob` are accepted for
compatibility and change nothing on the document path. (`core/vectors.py` still
contains the memory-mapped pack earlier READMEs described; it is covered by
tests but is not on the production path.)

### Near-duplicates collapse

`core/group.py`. Two rows that say the same thing are one row with a badge:

- **versions** — `resume.docx`, `resume_v2.docx`, `resume-final.docx`,
  `resume (1).docx`, `итоговый_отчет_в2.docx` group by a normalised stem inside
  one folder. Conservative on purpose: merging two genuinely different documents
  is worse than missing a merge, so `report` and `report_2024` stay apart.
- **copies** — the same file copied into two folders is one row. Same name and
  same sha256, different path. Same bytes under a *different* name stay
  separate, because a name is usually the reason the user kept the second copy.
- **bursts** — screenshots of the same screen within 15 minutes, in the same
  folder, at the **same pixel size**, within 10 bits of a 63-bit dHash **and**
  sharing 60% of their OCR words. Every one of those conditions comes from a
  false positive on real data: dHash resizes to 9×8 first, so it is blind to
  scale and scored one icon exported at 30, 44, 71 and 1024 px as identical.
  Hence the size floor (640 px — a screenshot is a screen, not a 32×32 sprite
  frame) and, when neither side has OCR text to confirm the match, a near-exact
  hash (≤2 bits). A wrong merge hides a file; a missed one leaves an extra row.

Clicking the badge expands the group. The badge is a fact, not decoration: it
tells you the row you see is the one the ranker picked out of N.

Bursts need a perceptual hash, which arrived in schema v4. An index built by an
older version gets it backfilled at the end of `autofind index` — decode only,
no OCR.

## Embedders

| Role | Default | Upgrade |
|---|---|---|
| Text | `hashing-384` (words + char 4-grams) | `static-e5` (token table distilled from e5) or `e5-small` int8 ONNX |
| Visual | `layout-228` (colour, layout, edges) | `CLIP ViT-B/32` int8 ONNX, text-to-image |

```bat
autofind model download e5        rem ~/.autofind/models/e5-small/ (pinned SHA-256, hf-mirror fallback)
autofind model status
python tools\distill_static.py    rem optional: static-e5 table from the e5 weights
autofind clip                     rem CLIP weights (not pinned, see below; works from the source tree only)
```

```
~/.autofind/models/e5-small/model.onnx + tokenizer.json
~/.autofind/models/static-e5/table.bin + tokenizer.json
~/.autofind/models/visual.onnx + textual.onnx + tokenizer.json
                       (+ textual_multi.onnx, tokenizer_multi.json for ru/zh queries)
```

The weights do not switch anything by themselves. Both the indexer and the server
default to `hashing`, and `--embedder auto` means "whatever `AUTOFIND_EMBEDDER`
says, otherwise hashing". The variable is read by the server, the watcher, MCP
and every CLI command; only `index` and `search` take `--embedder`. Set to `auto`
explicitly, it means static-e5 when that table is installed, else e5, else
hashing. To use a semantic model, index with
`autofind index … --embedder e5` (or `static`) and start the server with
`AUTOFIND_EMBEDDER=e5` (or `static`). `pip install 'autofind[onnx]'` adds the
runtime. The index records which embedder built it and refuses to mix two, so
switching means reindexing — deliberate, not an oversight.

The e5 download pins a revision, a byte length and a SHA-256 for each file. The
CLIP download (`tools/fetch_clip.py`) fetches from a `main` branch without a
pinned revision or a hash check.

## Privacy and encryption

Three separate promises:

1. **Nothing leaves the machine unless you ask.** The only network calls are the
   explicit `model download`, `ocr download`, `clip` and `update` commands. The
   HTTP server binds to 127.0.0.1, rejects foreign `Host` and `Origin` headers
   and cross-site `Sec-Fetch-Site`, and every browser request to `/api/*` carries
   a per-boot session token (`X-AutoFind-Token`) injected into the served HTML.
   `/api/open` and `/api/reveal` are POST-only; `/mcp` needs the bearer token
   from `~/.autofind/mcp_token`.
2. **Some things never enter the index.** `core/privacy.py` drops password
   stores, key material, browser profiles and cloud-credential folders before
   their content is read: `.ssh`, `*.kdbx`, `wallet.dat`, Chrome/Edge/Firefox
   profile directories, `*.env`, `*password*`-style names. The filter is on by
   default, split into eleven switchable categories — keys, passwords, wallets,
   browser, mail, clipboard, databases, business, finance, medical, secrets — and
   `autofind privacy purge` removes what slipped in earlier. Source files are
   exempt from the broad name globs: Blender ships `secrets.py`, and indexing a
   standard-library module is not an incident.
3. **The index can be sealed.** `autofind seal on` encrypts the stored texts,
   OCR text, thumbnails and symbol bodies with AES-256-GCM and rebuilds BM25 as
   an encrypted sidecar; `autofind seal off` reverses it. The key is
   `~/.autofind/vault.key`, wrapped with DPAPI for the current Windows user, or
   derived from a passphrase (`autofind vault passphrase`, Argon2id, at least
   eight characters). File names, paths, sizes and dates stay in clear so that
   search keeps working. `autofind backup` packs the index into a ZIP; `vault.key`
is deliberately not part of it, so copy the key separately if the archive has to
be readable elsewhere.

Screen memory (`autofind screen now`, the **Screen memory** tab) captures the
screen on demand, OCRs it and stores the text encrypted in
`~/.autofind/screen-memory.db` with its own DPAPI-wrapped key. There is no
background capture; nothing is written until you ask.

## Configuration reference

The data directory is `~/.autofind`, or whatever `AUTOFIND_HOME` points to.

| File | What it holds |
|---|---|
| `index.db` (+ `-wal`, `-shm`, `index.db.bm25.*`, `index.db.nameidx*`) | the index and its sidecars |
| `privacy.json` | the privacy switch and its enabled categories |
| `index-rules.json` | per-root rules: enabled, extra excluded dirs, exclusion patterns, max file size |
| `settings.json` | index defaults written by `autofind config`: `excluded_dirs`, `content_skip_over_mb` |
| `hotkeys.json` | the twelve keys of the classic interface |
| `types.json` | custom file-type tabs |
| `onboarding.json` | the first-run screen of the classic interface is done |
| `window.json` / `window.txt` | window geometry: pywebview / native shell |
| `app.port`, `app.lock`, `shell.pid`, `shell-show.flag` | single-instance plumbing |
| `mcp_token` | bearer token for `/mcp` over HTTP |
| `background.<ext>` | your own wallpaper |
| `autofind.log`, `.log.1`, `.log.2` | server log, rotated at 2 MB |
| `models/`, `ocr-indra/` | downloaded weights |
| `screenshots/` | `Ctrl+Alt+S` captures |
| `backup-last.json` | where the last backup went |

Environment variables:

| Variable | Effect |
|---|---|
| `AUTOFIND_HOME` | the data directory |
| `AUTOFIND_EMBEDDER` | `auto`, `static` or `e5` for the server, the watcher, MCP and every CLI command; unset means `hashing` |
| `AUTOFIND_PORT` | port for the native shell (default 8765; 8765–8784 are tried when busy) |
| `AUTOFIND_PASSPHRASE` | the vault passphrase for non-interactive use |
| `AUTOFIND_MODELS_DIR` | where `model download` puts weights and where the embedders load them from (default `~/.autofind/models`) |
| `AUTOFIND_INDRA_PACK_DIR` | where the Indra OCR pack lives |
| `AUTOFIND_RAM_BM25=0` | keep BM25 on disk instead of memory |
| `AUTOFIND_RAM_LIMIT_MB` | evict caches when the server's working set exceeds this |
| `AUTOFIND_THREAD_POOL=1` | index with threads instead of processes (needs the native reader) |
| `AUTOFIND_NO_THREADS=1` | force worker processes |
| `AUTOFIND_NO_NATIVE=1` | do not use the `afnative` extension |
| `AUTOFIND_NATIVE_CRT` | with `afnative` loaded, use its older CRT reader instead of the Win32 reader (for A/B measurements) |
| `AUTOFIND_NICE=1` | lower the indexing process to below-normal priority |
| `AUTOFIND_FAST_INDEX=1` | `synchronous=OFF` for a Store connection; `autofind index` sets it itself for that run, the server keeps `NORMAL` |
| `AUTOFIND_NATIVE_HASHING=1` | opt-in Rust `af_hashing` vectors when the DLL is present (exact vector parity tested; Python fallback otherwise) |
| `AUTOFIND_FAST_NAME_SLICE=1` | opt-in cached `memoryview` reads of name-index name/path records (same results; faster listing/filter queries) |
| `AUTOFIND_DEFER_SMALL_SNIPPETS=1` | opt-in decoding of snippet text only for the visible rows of small-pool queries (same result payload) |
| `AUTOFIND_RAW_NEW_PATH=1` | opt-in exact-path keys for the fresh-index new-path marker; a miss falls back to the database conflict check |
| `AUTOFIND_BATCH_FILE_WRITES=1` | opt-in single SQLite savepoint per prepared batch for quiet offline indexing (`index --quiet`); observable/cancellable runs keep per-file writes |
| `AUTOFIND_BATCH_CONTENT_REVISION=1` | opt-in one `bm25_content_revision` marker write per transaction; Store readers flush it before reading, raw SQL sees it at commit |
| `AUTOFIND_NATIVE_LISTING=1` | opt-in exact native Rust top-k for broad metadata listings and numeric ties; [measurements and build recipe](native/listing/README.md) |
| `AUTOFIND_NATIVE_TAB_MASKS=1` | opt-in packed Rust filename-mask filtering for broad unsealed metadata listings; [Windows HTTP measurements and guards](docs/decisions/native-tab-masks.md) |
| `AUTOFIND_NATIVE_BM25_SCORE=1` | opt-in exact native fused BM25 score for broad unsealed postings, with runtime calibration and NumPy fallback; [measurements](docs/decisions/native-bm25-score.md) |
| `AUTOFIND_NATIVE_BM25_SCOPE=1` | opt-in exact native narrow-scope posting intersection, preserving global BM25 statistics and ties; [measurements](docs/decisions/native-bm25-scope.md) |
| `AUTOFIND_SHARE_WINDOWS_OCR_BITMAP=1` | opt-in reuse one verified direct Windows bitmap between language packs, without changing OCR output; [measurements](docs/decisions/shared-windows-ocr-bitmap.md) |
| `AUTOFIND_NATIVE_INDRA_DESKEW=1` | optional fused Rust thumbnail angle scorer, exact NumPy fallback; [measurements and build recipe](native/indra_deskew/README.md) |
| `AUTOFIND_NATIVE_INDRA_LINES=1` | optional exact Rust reduction of existing detector labels, no model change; [measurements](docs/decisions/native-indra-lines.md) |
| `AUTOFIND_LAZY_INDRA_RECOGNIZERS=1` | opt-in lazy verified recognizer graph initialization, with eager fallback for custom or unverified packs; [measurements and limitations](docs/decisions/indra-lazy-recognizers.md) |
| `AUTOFIND_INDRA_ORT_MMAP=1` | opt-in qualified ORT model mapping on the verified host/runtime/cache, exact ONNX fallback; [measurements](docs/decisions/indra-ort-mmap.md) |
| `AUTOFIND_RELEASE_NOTIFY_WEBVIEW=1` | opt-in close the auxiliary tray notification WebView after dismissal; main interface remains unchanged; [measurements](docs/decisions/release-notify-webview.md) |
| `AUTOFIND_LOCAL_SQLITE=1` | explicit isolated Windows CPython 3.13 source-build experiment with verified official SQLite 3.55.0; fails closed if unavailable/incompatible; [scope and provenance](native/sqlite-runtime/README.md) |
| `AUTOFIND_WEBVIEW_IDLE_MEMORY=1` | manual Windows experiment: ask WebView2 for lower memory and suspend the hidden main page after collapse; restores the same page; [measured limits](docs/decisions/idle-webview-memory.md) |
| `AUTOFIND_LOCAL_NAME_ONLY_BATCHES=1` | opt-in bounded local preparation only when the entire pending queue is proven metadata-only; mixed queues retain workers; [measurements and limitations](docs/decisions/local-name-only-batches.md) |
| `AUTOFIND_NATIVE_SCANNER=1` | opt-in compact native Windows directory enumeration for verified wide folders, with safe legacy fallback; [measurements and limitations](docs/decisions/native-directory-scanner.md) |
| `AUTOFIND_LAZY_LISTING_PAGE=1` | opt-in hydrate only visible hits for grouped read-only metadata listings; [benchmarks and guards](docs/decisions/lazy-listing-page.md) |
| `AUTOFIND_BORROW_WINDOWS_OCR_RGB=1` | opt-in lower peak memory for large decoded RGB images with built-in Windows OCR on verified Pillow 12.0.0; [decision and measurements](docs/decisions/borrow-windows-ocr-rgb.md) |
| `AUTOFIND_RETAIN_VERIFIED_BLOB=1` | opt-in keep identical packed non-text blobs of at least 4 KiB only after byte-exact proof (less write amplification; sealed/force unchanged) |
| `AUTOFIND_BOUNDED_SCAN_REPORT=1` | retain exactly the total sensitive-path refusal count and first five examples without keeping unused path names; [measurements](docs/decisions/bounded-scan-report.md) |
| `AUTOFIND_EVICT_STALE_FILEVECS=1` | opt-in release superseded large vector cache ownership before verified same-scope refresh; [measurements and guards](docs/decisions/evict-stale-filevecs.md) |
| `AUTOFIND_SHOW_TIMINGS` | `autofind index` prints the per-stage timings |
| `AUTOFIND_KEEP_TEMP_MAX_AGE` | seconds before an abandoned updater staging directory counts as stale (default 86400) |
| `AUTOFIND_GRACE_SECONDS` | seconds during which `.part` files are never removed (default 3600) |
| `AUTOFIND_SIDECAR_MAX_AGE` | seconds before old migration copies and superseded vector packs count as stale (default 259200) |
| `AUTOFIND_VERBOSE` | log every request to the console |
| `AUTOFIND_HIDDEN=1` | native shell: start in the tray with no window (the launcher sets it from `--hidden`) |
| `AUTOFIND_LAZY_WEBVIEW=1` | Windows native shell: defer WebView2 until the first open when launched hidden; the backend/tray stay alive, and the opened document stays resident to preserve state ([measurements](docs/decisions/lazy-hidden-webview.md)) |
| `AUTOFIND_WINDOWED=1` | native shell: framed, resizable window with the saved geometry |
| `AUTOFIND_NO_TRAY=1` | native shell: no tray icon, and closing the window exits |
| `AUTOFIND_NO_HOTKEY=1` | native shell: do not register the show/hide chord |
| `AUTOFIND_HOTKEY` | native shell: the show/hide chord, e.g. `ctrl+alt+space` |
| `AUTOFIND_DB` | native shell: the index file its backend is started with |
| `AUTOFIND_LANG` | native shell: `ru` or `en` for the tray menu and the "still in the tray" card; unset follows the system UI language |
| `AUTOFIND_SHELL_DEBUG` | native shell: extra diagnostics on stderr |
| `AUTOFIND_SHOT_INDEX_ENDPOINT` | native shell: the route used to index a `Ctrl+Alt+S` screenshot (default: discovered from the server) |
| `AUTOFIND_FROZEN=1` | set by the launcher for its child process in the PyInstaller build; not meant to be set by hand |

The three age gates are applied by the cleanup that runs at the start of every
`autofind index` run; a failure there never blocks indexing.

`IndexConfig` defaults: chunks of 1200 characters with 200 overlap, files up to
20 MB, thumbnails 320 px, OCR languages `rus+eng` for Tesseract, the fallback OCR
pass on, the privacy filter on, watcher interval 2 s and settle 1 s, worker count
automatic.

## Tests and development

```bash
python -m pip install ".[dev]"
python -m pytest -q tests
python -m ruff check .
python -m mypy
npm ci
npm test
npm run verify:browser         # optional: playwright-core + Edge + a running UI
```

GitHub Actions runs lint and type checking on Ubuntu, pytest on Windows (Python 3.11–3.13) with a 65% branch-coverage floor, Node UI tests, a clean dependency install and Ubuntu compile/import smoke. See [CI runs](https://github.com/stillerDev/autofind/actions). Native-only tests need the corresponding built extension; a skip is not a pass. Browser smoke checks should use an isolated profile.

Reproducible search/quality and performance experiments are in `tools/`; benchmark results stay local. Add regression tests and verify actual behavior before promoting experimental optimizations.

## Known limitations

- **Local trust boundary:** the browser session token is a CSRF defense, not authentication between Windows users. Processes running as the same user may access local index files. Use the passphrase vault and filesystem permissions as appropriate.
- **Renames:** unchanged-content moves recognised by the indexer preserve identity, pins, notes and tags. Ambiguous copying/deletion or simultaneous content changes may be treated as new files.
- **Retrieval:** quoted phrases enforce word order; ranked facets may be estimates. The default hashing embedder is lexical, not a trained semantic model. E5/CLIP and experimental query plans require explicit configuration.
- **Previews:** only supported, accessible and verified files show content. Locked/privacy-filtered files cannot be read from disk as a fallback; unsupported formats may show metadata only.
- **Scale:** RAM, p95 latency, index size and relevance depend on corpus, enabled features and hardware. Max is not automatically better.
- **Portability:** Windows is the desktop target. Ubuntu compile/import smoke is not a native Linux/macOS desktop release.
- **PST and optional extractors:** PST reading is best-effort; some extractors and OCR/semantic features require additional dependencies or models.
- **Release signing:** trust only verified signed packages; an empty pinned public key disables signature pinning. Main is a source branch, not proof of a packaged release.

## License

MIT.
