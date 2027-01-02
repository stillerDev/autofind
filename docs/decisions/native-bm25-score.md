# Optional fused BM25 posting score (Windows x64)

`AUTOFIND_NATIVE_BM25_SCORE=1` opts into a separate SHA-256-checked ABI-1
Rust DLL. Default is off. This uses the **existing** BM25 CSR postings,
packed term frequencies, lengths and private token score array. It adds
neither another index nor a vocabulary/dense-cache copy. No database or
sidecar format changes.

For unsealed committed retrieval with the ordinary InRamBM25 ranker and
a term with at least 8,192 postings, Rust validates the entire posting and
max-updates the query buffer in place. NumPy's usual gathers, float32
denominator and float64 numerator arrays, gathered previous scores, and
assignment are not materialized. The native call handles only int32
positions, uint16 TF and float32 lengths/scores. Input mapping alignment
isn't assumed; output is aligned and private. Failure returns before any
write. No speculative arithmetic, double ownership or persistent memory.

Keep the exact Python global IDF, scoring constants, float32 intermediate
rounding, float64 numerator, division/cast order and equal-value
`maximum` sign-zero behavior. Refuse non-NumPy-2 scalar promotion and
run a small bit-exact calibration. Legacy dtypes, invalid positions,
non-finite scores/lengths, out-of-range values, noncontiguous or aliased
arrays, corrupt/missing libraries, sealed rankers and small postings retain
their existing fallback. The query tokenizer (including CJK and
compound identifiers), term-range search, prefix cap, compound
requirements, token accumulation order, scope membership and NumPy
argpartition/argsort ranking **do not change**. A sealed Store never
requests the native path, including legacy materialized sealed sidecars.
Cold SQLite FTS5 retrieval and the existing small sparse scorer are unchanged.

## Measurements

`python tools/bench_native_bm25.py` reproduces both sets below on generated
data only. No personal index or filesystem walk. Single process on Windows
with NumPy 2.5.1, 120,000 synthetic direct rows and 24,576 synthetic indexed
documents with repeated English/Cyrillic/CJK terms and compounds. Direct
times are 10 repeats per arm, alternating ABBA, whole per-term score
method with identical input/output buffers; allocation numbers are
separate tracemalloc peaks **after** allocation of the score buffer.

| Direct BM25 stage | Python ms | Rust ms | Traced peak scratch bytes, Python → Rust |
|---|---:|---:|---:|
| 120k dense postings | 2.304 | 0.471 | 2,947,220 → 1,068 |
| 40k sparse postings in 120k rows | 0.701 | 0.171 | 1,027,196 → 1,068 |

Tracemalloc records Python/NumPy-hooked allocations, **not process RSS,
private working set, total indexing RAM or overall native allocations**.

Warm HTTP uses the actual loopback API, a ready fingerprinted in-memory
BM25 ranker (same identity throughout comparison), and cold response cache
per request. The fixture has 24,576 rows. Both arms enable the same
native-fuzzy, fast-name-slice and deferred-small-snippet options. Each
case gets one reference request and two ABBA rounds. All 80 repeated JSON
payloads were identical to the corresponding reference other than timing.
This is the measured scale and workload; not a claim for every query.

| Query | HTTP ms off → on | BM25 posting-score stage ms off → on |
|---|---:|---:|
| report | 4.983 → 4.270 | 0.567 → 0.193 |
| report invoice | 5.760 → 5.639 | 1.580 → 1.194 |
| отчёт | 5.473 → 4.044 | 0.392 → 0.160 |
| 中文报告 | 6.269 → 4.855 | 1.164 → 0.461 |
| shift_carry report | 7.311 → 5.764 | 2.164 → 1.060 |
| report report | 6.473 → 5.495 | 1.408 → 0.344 |
| report invoice, offset 51 | 5.166 → 4.750 | 1.539 → 1.125 |
| raretext (no kernel) | 4.600 → 3.918 | 0.096 → 0.245 |
| missingword (no kernel) | 2.546 → 2.643 | 0 → 0 |
| name:doc-355 (no kernel) | 3.225 → 2.949 | 0 → 0 |

No gain is attributed to the control variations without kernel calls.
For `report invoice`, the total time gain is small despite posting
scoring improvement. Regression tests additionally compare every output
FP32 bit for generated TF/length/current-score arrays, aligned and
unaligned columns, invalid/unsupported input, tied rank ordering, Unicode
queries, scopes and sealed/default policy.
