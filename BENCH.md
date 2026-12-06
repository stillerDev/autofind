# Benchmarks: AutoFind v12 vs Kensaku-new 1.0.17

This is the **single canonical benchmark log**. README, README.ru and the
release notes quote this file instead of keeping their own tables. Every row
names its corpus and generator; numbers from different generators are never
mixed into one table.

Same machine, same generated corpora (synthetic text: word + index + extension
over ~100 folders, ~1 in 8 Cyrillic names, 6 extractable extensions, 2 large
files per 1000 so content search has substance). Kensaku built from source,
commit `9585797`, sandboxed with `KENSAKU_DATA_DIR`. AutoFind on schema v12.

Cold = CLI process start to result, 7 queries × 3 runs, best of each, median
over queries. Warm = HTTP round trip, 7 queries × 11-15 runs, median of each,
measured after every lazy build settles. Memory = server process private (USS).

## Indexing

| Corpus | AutoFind | Kensaku | AutoFind db | Kensaku db |
|---|---|---|---|---|
| 1 000 files | **1.9 s** (522/s) | 2.1 s (469/s) | 0.9 MB | 2 MB |
| 10 000 files | 7.2 s (1 391/s) | **2.5 s** (4 022/s) | 6.9 MB | 6 MB |
| 100 000 files | 42.7 s (2 343/s) | **24.3 s** (4 123/s) | 68.1 MB | ~113 MB |
| 1 000 000 files | 846 s (1 182/s) | **399 s** (2 505/s) | 660.8 MB | 291 MB |

Kensaku's Rust indexing scales flatter — roughly 2-3× faster from 10k up.
AutoFind's 1M run exposed and fixed a real O(n²): the `files` view trigger
swept orphan directories with a full-table `NOT IN` on every updated row;
the targeted cleanup restored a flat 1 182 files/s.

## Search

| Corpus | Cold AutoFind | Cold Kensaku | Warm AutoFind | Warm Kensaku |
|---|---|---|---|---|
| 1k | 227 ms | **78 ms** | **15.3 ms** | 24.7 ms |
| 10k | 269 ms | **116 ms** | 16.4 ms | **11.9 ms** |
| 100k | **382 ms** | 835 ms | **18.0 ms** | 29.9 ms |
| 1M | **1 601 ms** | 5 144 ms | **34.4 ms** | 107.9 ms |

- Tiny corpora: kensaku's Rust binary starts in ~80 ms against our ~200 ms
  Python boot — they own the 1k cold start, and 10k warm is a wash.
- From 100k the picture inverts and widens: 2.2× faster cold at 100k, 3.2× at
  1M; warm 1.7× at 100k and 3.1× at 1M. The 1M warm number is the fingerprinted
  mmap BM25 sidecar doing its job — postings leave private memory, and the
  content channel stays fast at any corpus size.

## Server memory (private, USS)

| Corpus | AutoFind serve | Kensaku serve (+daemon) |
|---|---|---|
| 1k | 38 MiB | 6 MiB (+daemon) |
| 10k | 62 MiB | 9 MiB (+daemon) |
| 100k | **57 MiB** | 101 MiB (+daemon) |
| 1M | 565 MiB | **341 MiB** (+daemon) |

kensaku's serve is lean at small corpora (nothing loaded yet); from 100k our
mmap-first design (nameindex blobs, BM25 postings, vector pack — all
file-backed) wins clearly. At 1M their 341 MiB beats our 565 MiB: the
remaining fat on our side is per-query Python state at that scale (a
1M-entry usage map, the packed-bits vector cache), which is the next
optimisation target.

## 1M hardening run (2026-12-04, `tools/make_corpus.py`)

The head-to-head table above uses the shared Kensaku corpus generator. This
second run used the deterministic generator written for the 1M regression,
so **do not compare its absolute numbers with the table above** — it measures a
different corpus (uniform synthetic text, no PDF/DOCX/OCR). It is kept because
it exposed two real scale cliffs and verifies they are gone.

| Metric | Before the fixes | After |
|---|---|---|
| Indexing 1M files | — | 510.3 s (1 960 files/s), 0 errors |
| Index on disk | — | 636.6 MB (668 B/file) |
| Fuzzy name query | 956 ms | 118 ms (bloom mask pushed into SQL) |
| First query without a name sidecar | 14.93 s / 1 507 MB peak | ~165 ms (SQL path above 200k files) |
| Cold CLI on 1M | — | 0.43 s, of which the search itself is 165 ms |

20 000 files on the same generator: 1 598 files/s, 661 B/file — throughput does
not fall at 1M. Still unmeasured: incremental update at 1M, and a real corpus
with PDF/DOCX/OCR (the generator writes only uniform text files).

## Where each engine wins

| | AutoFind | Kensaku |
|---|---|---|
| Process start | — | ✅ (~80 ms vs ~200 ms) |
| Indexing speed | 1k only | ✅ 10k-1M (2-3×) |
| Cold search | ✅ 100k+ (2.2-3.2×) | ✅ 1k-10k |
| Warm search | ✅ 1k, 100k (1.7×), 1M (3.1×) | ✅ 10k |
| Index size | ✅ 100k (−40%) | ✅ 1M (−56%) |
| Server memory | ✅ 100k (×1.8) | ✅ 1k, 10k, 1M |
| Content coverage | ✅ 104k chunks vs 8k docs | — |
| Text-to-image (ru/zh) | ✅ CLIP | — |
| Encryption at rest | ✅ AES-256-GCM | — |

## Native shell startup (2026-12-06, instrumented build)

`tools/bench_startup.py` starts the Rust shell with `AUTOFIND_SHELL_DEBUG=1`
in an isolated `AUTOFIND_HOME` and parses the `[shell] <mark> <ms>` lines.
Two cold runs completed the native and backend phases; the agent sandbox
cannot finish WebView2 initialization (`init-enter` fires, but
`WebViewBuilder::build()` never returns), so `splash`, `navigate` and
`page-ready` are **not** available here and warm start is not claimed.

| Run | `window-built` | `backend-spawned` | `backend-listening` | `backend-event-sent` |
|---|---:|---:|---:|---:|
| 1 | 40.0 ms | 2 095.7 ms | 3 624.4 ms | 3 624.6 ms |
| 2 | 39.2 ms | 2 071.0 ms | 3 592.8 ms | 3 592.9 ms |
| Median | 39.6 ms | 2 083.4 ms | 3 608.6 ms | 3 608.8 ms |

The native frame is up in ~40 ms; the Python backend is the cold-start tail
(~3.6 s in this environment). The `page-ready` mark is wired into the shell
and the real page, but needs a normal desktop session to be measured: run
`python tools/bench_startup.py --runs 3` outside the automation sandbox. Each
run keeps its own home and writes `shell.stderr.log`, so a failed WebView
initialisation is diagnosable instead of silently guessed.
