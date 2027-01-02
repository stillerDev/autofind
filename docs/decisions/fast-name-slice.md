# Optional cached memoryview name-blob slicing

Set `AUTOFIND_FAST_NAME_SLICE=1` before opening a search store to read
`NameIndex` name/path/lower records through cached `memoryview` objects instead
of slicing the NumPy/memmap blob for every accessor call. Default is off.

## Hypothesis and baseline

Listing and filter queries materialise the fixed grouping window through
`NameIndex.name()` and `NameIndex.path()`. Each accessor sliced a memmap array,
allocating a NumPy view and running its finalizer for every short record. On a
20,000-file synthetic corpus with the default hashing-384 embedder and a warm
read-only store, the 46-query probe set had a median-of-medians latency of
2.78 ms and p90 of 4.58 ms; listing queries spent most of their time in those
short record slices.

## Change

`_slice` caches one validated one-dimensional, C-contiguous byte `memoryview`
per blob (at most four per index) and copies only the requested record with
`tobytes()`. Non-byte, non-contiguous or otherwise unsupported buffers keep the
existing `bytes(buf[start:end])` path. The index remains file-backed; no data
is loaded eagerly and no on-disk format, schema, model or ranking rule changes.

## Measured result

Same corpus, runtime, embedder, queries and fixed scoring clock in both arms;
ABBA order with two runs per arm and 15 timed repetitions per query:

- 46-query median of per-query medians: 2.78 ms -> 2.41 ms (-13%).
- Mean of per-query medians: 3.23 ms -> 2.82 ms (-13%).
- p90 of per-query medians: 4.58 ms -> 3.54 ms (-23%).
- Filter/listing probes improved by roughly 22-47%, for example
  `ext:py` 3.83 -> 2.81 ms, `sort:largest` 5.15 -> 2.72 ms and
  `sort:oldest` 4.60 -> 2.88 ms.
- Result payloads were byte-for-byte equal for all 46 queries across all four
  runs: totals, facets, grouping, scores, paths, snippets and channels.

This is a measured win on one synthetic text corpus and one Windows runtime, not
a universal latency guarantee. Keyword-query changes were within noise.

## Verification and rollback

Affected tests: `tests/test_nameindex_fast_slice.py` plus the existing
name-index, search, ranking, listing and grouping tests (317 passed). Ruff and
mypy pass on the changed module. Disable the option (or revert the commit) to
return to the previous slicing path; the opt-in flag is the rollback switch.
