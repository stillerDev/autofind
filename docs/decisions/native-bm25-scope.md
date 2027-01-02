# Exact narrow-scope warm BM25 query plan

Opt in with `AUTOFIND_NATIVE_BM25_SCOPE=1`; default off. Windows x64 only
with the separately checksummed ABI-1 scope DLL. The existing native
per-posting BM25 scorer (`AUTOFIND_NATIVE_BM25_SCORE`) is an independent
option and remains the ordinary fallback. No persisted index/layout
changes or new persistent caches.

For an ordinary unsealed committed in-RAM ranker of at least 16,384 rows,
with at most 512 admitted chunk IDs and strictly less than 1% of corpus
rows, use the existing packed CSR without allocating full-corpus dense
score and token-score arrays. A bounded native scan resolves the requested
IDs in actual row order (IDs can become nonmonotone after reindexing).
It validates finite bounded document lengths, then intersects each
relevant sorted posting list, validating the *whole* list, before Python
gathers scoped TF/length entries and scores them with its original
NumPy operations and **global** IDF and average length.

The query tokenizer, CJK bigrams, exact-prefix fallback, first-200 prefix
expansion cap, maximum per token, repeated-token addition order and
scoped lexsort by descending score and then chunk ID remain intact.
The unusual existing compound requirement must only be enabled when its
intersection is nonempty across the entire corpus. When no scoped row
satisfies all existing compounds, a separate native streaming existence
proof checks the validated global postings; it distinguishes a global
witness outside this scope from globally incompatible compounds (which
legacy BM25 does not use as a requirement). There is no global temporary
boolean mask and no substitute heap tie policy.

Missing/corrupt DLL or exports, unsupported arrays, non-finite/out-of-range
lengths or averages, malformed postings, unsupported query/scope bounds,
sealed/segmented stores and larger scopes take the previous path.
The earlier single-sparse-term fast path still takes precedence.
Unscoped search and cold SQLite FTS retrieval never enter this plan.
One query's native scratch is bounded by the 512-row scope; no new
corpus-sized private allocation survives the request.

## Warm and FTS-path measurement

`python tools/bench_scoped_bm25.py 24576` and
`python tools/bench_scoped_bm25.py 120000` create disposable synthetic
SQLite indexes, one at a time, with 8-, 128-, 512- and 1024-chunk directories
and a large external corpus. Text includes repeated English, Cyrillic,
CJK, compound identifiers and globally incompatible compound pairs. The
warm ranker is the actual fingerprinted Store ranker, not an injected
score result. Actual HTTP response cache is cleared before each request;
both arms enable existing native BM25, native fuzzy, scope-index,
fast-name-slice and deferred-small-snippet options. The separate
`baseline` argument measures the established path only.
Corpus and cache bytes: 5,167,818 and 23,169,849, respectively.

At each size, 13 warm HTTP cases get a reference request and two ABBA
rounds. All 208 repeats exactly match their reference JSON excluding
elapsed time, with 76 successful native scope plans. Four FTS controls
per size explicitly force the ordinary FTS path (the path used until a
warm ranker is ready) on the real HTTP entry point, with 32 exact repeated
payloads. These are forced cold-retrieval-path controls, **not cold app
launch times**. The kernel is not used by FTS.

Representative measured HTTP and lexical-stage medians in milliseconds
(Windows x64, NumPy 2.5.1):

| Rows / scope / query | HTTP off → on | BM25 off → on |
|---|---:|---:|
| 24,576 / 8 / report invoice | 4.193 → 4.172 | 0.659 → 0.500 |
| 24,576 / 128 / shift_carry report | 5.921 → 4.600 | 0.986 → 0.501 |
| 24,576 / 128 / 中文报告 | 5.818 → 5.579 | 0.710 → 0.414 |
| 120,000 / 8 / shift_carry report | 9.494 → 6.506 | 4.393 → 1.059 |
| 120,000 / 128 / report | 7.223 → 5.653 | 1.662 → 0.499 |
| 120,000 / 128 / report report | 9.021 → 6.436 | 2.327 → 0.639 |
| 120,000 / 128 / отчёт | 8.170 → 5.414 | 1.785 → 0.506 |
| 120,000 / 128 / 中文报告 | 8.701 → 7.186 | 3.083 → 0.829 |
| 120,000 / 128 / shift_carry report | 12.110 → 7.702 | 5.502 → 1.126 |
| 120,000 / 128 / alpha_beta gamma_delta | 11.653 → 8.781 | 4.780 → 1.471 |
| 120,000 / 512 / report invoice | 9.455 → 8.136 | 2.690 → 0.965 |
| 120,000 / 512 / 中文报告 | 11.316 → 8.027 | 3.052 → 0.952 |

Small-corpus total HTTP changes can be flat or noisy. Wide, unscoped,
24,576-row/512-scope (above the 1% cap) and the 120k rare single-term
control had no scope-kernel successes. FTS controls vary with system
load; no gain is attributed to those cases.

## Direct scoped BM25 query allocation and latency

Direct `report invoice` queries use the same actual warm ranker and
chunk IDs from the Store. Existing native BM25 on in both arms. Six
repeats per arm in ABBA for timing; separate traced allocation sample.

| Rows / scope | Direct ms off → on | Traced peak bytes off → on |
|---|---:|---:|
| 24,576 / 8 | 0.629 → 0.263 | 356,144 → 15,967 |
| 24,576 / 128 | 0.463 → 0.221 | 356,144 → 23,895 |
| 24,576 / 512 (fallback) | 0.496 → 0.495 | 356,096 → 356,104 |
| 120,000 / 8 | 1.495 → 0.371 | 1,114,660 → 15,919 |
| 120,000 / 128 | 1.975 → 0.558 | 1,114,612 → 23,655 |
| 120,000 / 512 | 1.869 → 0.717 | 1,114,660 → 48,343 |
| 120,000 / 1024 (fallback) | 1.740 → 2.131 | 1,114,660 → 1,114,668 |

All ordered direct rank/score results match exactly. Tracemalloc tracks
Python/NumPy-hooked allocations for the search call, **not total
process RSS or persistent ranker size**. Native scope queries here reduce
that measured transient peak by 93–99%. The result is deliberately
limited to the chosen workloads and bounds, not a generalized search or
RAM claim.

Regression tests include bitwise scores and ordering, Unicode and repeated
tokens, >200 prefix variants, a compound witness outside scope, disjoint
global compounds, unsorted/duplicate chunk IDs, int32/int64 and unaligned
mapped columns, no corpus-sized score allocations, corrupted postings
outside scope, non-finite lengths, default/sealed/unscoped policy and
missing or corrupt libraries.
