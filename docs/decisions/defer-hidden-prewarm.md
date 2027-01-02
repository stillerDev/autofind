# Optional hidden native start without speculative rank-cache warming

Separate opt-in launcher: `AutoFind-RND-Background-RAM.cmd` (also
`AutoFind-RND-RAM.cmd --background`). It uses the existing RAM profile,
the already supported native lazy-WebView option, actual hidden startup
with tray (no extra global hotkey), plus `AUTOFIND_DEFER_HIDDEN_PREWARM=1`.
Visible/default launchers do not hide the window or enable this policy.

The backend accepts the option only on Windows, with lazy WebView enabled
and the existing native shell's PID file matching the actual parent
`autofind-shell.exe`, and exactly its main AutoFind HWND confirmed hidden.
Direct CLI/browser serving and an already visible parent preserve the
ordinary behavior. This works with the existing shell binary and does not
require a UI rebuild.

## Preserve cold/warm ranking semantics

Startup still opens the Store, including the established schema/migration
checks; required symbol backfill, reclassification, integrity diagnostics,
watcher/index/progress, WAL checkpoint and health paths are unchanged.
The listener/readiness endpoint still becomes available; when deferred,
`warm_ms` is null and `rank_cache_warmup` explicitly reports deferred,
on-demand, or primed-on-demand rather than implying caches were ready.

Deferral is intentionally conservative and all-or-nothing. For a committed,
unsealed corpus, the existing name sidecar must reopen via its canonical
loader (unless at most 4096 names), and the existing BM25 mmap sidecar must
reopen via its canonical loader (unless below the RAM-ranker chunk threshold).
These temporary views are released, not published as process caches.
The exact database identity, names fingerprint and content fingerprint are
checked around the proof. A missing, corrupt, stale, unverified, or sealed
ranker keeps the original eager warm-up. This avoids changing the first
query from the vectorized name path to large-corpus SQL, or from the warm
BM25 path to the asynchronous cold FTS fallback simply to reduce memory.

The first actual uncached GUI/export/compare search or MCP search/answer
invokes a once-only demand barrier on the retained reader before ranking.
Health, empty queries, MCP negotiation/tools/guide, metadata/recent, and
startup's optional synthetic requests do not activate it. The barrier
only warms still-current, reopenable sidecars, and does not start
speculative work if a job runs, shutdown begins, or seal/restore retired
the reader. Such requests use the established normal query path and its
own current-generation checks. Concurrent callers serialize through
the demand lock; startup/lock waits are bounded (2 seconds), with the
ordinary query path as fallback if boot is not finished. There is no
new worker or retained ranker from this mechanism. Real queries still
populate the response cache, but the original common/recent speculative
HTTP searches are skipped for accepted background deferral, rather than
replayed on top of the user's first query.

This shifts actual warm-cache page faults to demand. Cold-query time and
rank parity must be measured, not inferred. A visible rich WebView remains
the same product and is not expected to reach 100 MiB.

## Reproduction on a current native shell

```powershell
python tools/bench_hidden_deferred_prewarm.py --shell PATH_TO_EXISTING_AUTOFIND_SHELL --first mcp
python tools/bench_hidden_deferred_prewarm.py --shell PATH_TO_EXISTING_AUTOFIND_SHELL --first gui --modes 01
python tools/bench_hidden_deferred_prewarm.py --shell PATH_TO_EXISTING_AUTOFIND_SHELL --first index --modes 01
```

This seeds only a temporary synthetic metadata/text index and valid
ranker sidecars, then starts the real existing native shell from this
source's working directory. It exercises actual hidden readiness, MCP
before opening the rich UI, real GUI search, first/repeat API results
and a synthetic indexing job; no real user files, app profile or global
hotkeys are used. Windows process-tree summed working set can count
shared pages multiple times; USS is unique resident memory. Neither is
a universal hard RAM cap.

## Measurements on the existing W127 native shell

Windows, 100,000 synthetic names with 3,000 stored text chunks and
validated sidecars; same shell executable and unchanged rich UI. A/B in
ABBA order (0,1,1,0) for MCP-first requests; separate 0,1 pair for
GUI-first requests. Each arm uses a fresh temporary profile. Timings
include real local HTTP and actual visible GUI input/paint in WebView2.

| Metric | Legacy | Deferred |
| --- | ---: | ---: |
| Hidden startup tree working set, MiB (ABBA median) | 91.65 | 78.18 |
| Hidden startup backend working set, MiB | 69.29 | 56.19 |
| Hidden startup tree USS, MiB | 40.46 | 37.61 |
| Hidden startup backend USS, MiB | 37.42 | 34.58 |
| First MCP search, ms | 53.24 | 149.48 |
| Repeated MCP search, ms | 40.0 | 40.9 |
| After first MCP demand, hidden tree WS, MiB | 102.03 | 94.79 |
| First actual GUI input to visible hit, ms (separate pair) | 220.71 | 330.78 |
| GUI show to native window visibility, ms | 289.17 | 288.93 |

The first full payload, repeated payload, GUI payload and later API payloads
were exactly equal across those six arms, excluding only the API timer
field (no score, matched channels, ordering, snippet, or metadata omitted).
Hash of the combined canonical payload: `c9b4ddf2fcc719287f0f07d927e2874336820479bebc76ab35cf99917891fda3`.

The hidden saving is about 13.47 MiB working set (14.7%) and 2.85 MiB
unique resident memory (7.0%). It comes with about 100 ms additional
latency on the first real request. A visible shell still uses roughly
447--460 MiB summed tree working set; this does not meet the 100 MiB
visible-app target. Ordinary/default launch remains unchanged.


### Index mutation before first search

A first 100k-name indexing pair exposed a fixture issue: the new source
file used the current time, while the production rank score deliberately
includes a six-decimal time-dependent recency bonus. This caused an
unresolved first unique-query hash mismatch in that pair; all later queries
matched. We fixed only the fixture timestamp (not the scoring or payload
comparison) and ran a separate 20k-name/1,500-chunk pair. The real index
endpoint indexed exactly one synthetic text file successfully in each arm.
The candidate abandoned the stale startup proof (status `on-demand`).
The first search found exactly the same file with score 1.31, BM25 and fuzzy
channels, snippet, mtime, and all other payload fields. All later UI,
API-first and API-repeat payloads were also exactly equal, with combined
SHA-256 `e27db298a061b629f593a3ae128c8c2e9b400591afea0e09949b3da64d22731f`.
This second pair had a tree WS of 85.08 to 78.46 MiB before indexing and
87.81 to 83.89 MiB after the first real search. These are isolated fixtures,
not a blanket guarantee for concurrent mutations on all possible corpora.
