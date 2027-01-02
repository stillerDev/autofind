# Bound the cold name-index build peak (opt-in)

Cold startup of a large profile constructs the four UTF-8 name/path blobs and
an ASCII position table before publishing the established verified mmap
sidecar. Freezing a growable bytearray requires copying its bytes; sorting
512-KiB alpha tiles also allocates several simultaneous integer arrays.

`AUTOFIND_BOUNDED_NAME_BUILD_PEAK=1` keeps the same row stream and packed
format, but writes the four join buffers to BytesIO and freezes them with
immutable `getvalue()` bytes. This avoids an unconditional full-size copy on
CPython. Each completed stream is closed. The ASCII table builder uses 64-KiB
tiles instead of 512-KiB to bound sort and bincount scratch. Stable byte order,
offsets, dtypes, exact ranking and sidecar bytes remain unchanged. The ordinary
builder defaults are unchanged. No new files, schema, persisted format, cache
freshness or seal/privacy policy changes.

Actual production `run.py serve --no-browser` on Windows with W119 RAM profile
flags, hashing embedder, isolated synthetic DB with 100,000 file records
including 10,000 indexed text chunks and packed file vectors. ABBA, independent
processes and copied seed DB for each run, 25ms process-tree sampling; includes
startup readiness, status/OCR capability, stats, five real search/list queries,
repeated warm requests and post-query idle. Exact ordered hits/facets and repeat
payloads; no model-dependent quality change. OCR capability engine list stable;
its report has legitimate varying fixture-profile paths and is not included in
cross-profile byte-parity claims.

| Metric | Baseline median | Candidate median |
| --- | ---: | ---: |
| 100k overall peak WS (MiB) | 116.96 | 101.00 (-13.6%) |
| 100k overall peak USS (MiB) | 95.34 | 73.59 (-22.8%) |
| 100k post-query WS (MiB) | 99.09 | 99.08 |
| 10k overall WS (MiB) | 70.80 | 70.81 |

Steady-state mapped pages are not reduced by this cold-build optimization.
Median candidate startup/search peak is close to 100 MiB but not a strict
maximum or whole-app limit, and neural/OCR-processing workloads are not part of
this measurement. Timing is noisy; no broad search speed improvement claimed.
Tests compare exact binary sidecar bytes, all four name/path columns, Unicode
and ordering cases, and cross-compatible legacy/sealed build paths.
