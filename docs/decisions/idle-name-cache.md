# Expire idle mapped name-cache ownership (opt-in)

Large name/path sidecar mappings keep file-backed pages resident after a
search session, even though no query is using them. High private RAM and high
file-backed working set are different measurements; this addresses the latter
without a working-set trim or a change to search quality.

`AUTOFIND_NAME_CACHE_IDLE_SECONDS` accepts 5..3600 seconds, otherwise disabled
(default 0). In this explicit RAM-budget mode, a server-lifetime-owned worker
checks at most every five seconds for typical short timeouts (less often for
longer settings). Only when there is no admitted index request, active index
job, seal reservation or seal work may the cache expire. Only a mapped
NameIndex whose last cache access exceeded the requested quiet interval is
eligible. Heap/sealed builds are not evicted. The cache's own reference is
removed under its existing lock and epoch bumped exactly as on explicit
clear; no mmap close, working-set trim or process memory API is invoked. An
existing caller may keep an immutable reference until it finishes. Server
shutdown cancels the worker through the existing lifecycle event. The next
query follows the unchanged generation/fingerprint/seal verification and
reopens the existing sidecar, rather than rebuilding when still valid.

## Measurement and tradeoff

Windows production loopback HTTP, W119 RAM profile with the low-peak cold
builder enabled on both arms, hashing embedder, 100,000 synthetic file
records including 10,000 indexed content chunks and vectors. Four fresh
processes ABBA with same fixture profile path, mode 0 vs five-second expiry.
Each ran readiness, status/OCR capabilities, stats, five real name/content/
listing queries and warm repeat, 11 seconds idle, five uncached identical
queries, and another 11 seconds idle. 25ms process-tree memory sampling.

| Metric | Baseline median | Candidate median |
| --- | ---: | ---: |
| First idle WS (MiB) | 99.13 | 70.29 (-29.1%) |
| Second idle WS (MiB) | 99.15 | 69.98 (-29.4%) |
| First idle USS (MiB) | 43.54 | 43.10 (neutral/noisy) |
| Five uncached requests after idle | 0.090 s | 0.189 s |

All ordered hit/facet payloads, repeat/new-request results and OCR report
hashes matched exactly across all four runs. Candidate active-query peak was
99.25–103.79 MiB in the two runs; it is not an absolute maximum. The active
search peak and the native UI/other processes are outside the idle reduction.
The latency difference is the extra remap/fault and recreation of optional
query orders after quiet time, about 99 ms across this five-query group; warm
searches during continuous activity remain cached. Recommend 15–30 seconds
for an explicit budget launcher so natural typing does not repeatedly expire
the cache; five seconds was only the shorter experiment. Neural model or OCR
inference work can still require substantially more memory.

Tests cover actual mmap references through expiry, verified sidecar reuse,
heap/sealed fallback, invalid timeout, active request/seal/index-job admission,
and server-owned worker shutdown without waiting for the timeout.
