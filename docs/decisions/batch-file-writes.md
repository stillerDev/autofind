# Optional batch savepoint for prepared index writes

Set `AUTOFIND_BATCH_FILE_WRITES=1` before indexing to persist each prepared
batch of files (up to 64 files for text batches) under one SQLite savepoint
instead of one `SAVEPOINT`/`RELEASE` pair per file. Default is off. This is
limited to quiet offline runs (`index --quiet`, or direct `run_index` with no
progress/cancellation callbacks and `interactive=False`).

## Hypothesis and baseline

A fresh 20,000-file text index spent most of the parent process's critical
path inside the writer: single-worker profiling showed 163,490 `execute` calls
for 20,000 files, of which 40,000 were per-file `SAVEPOINT autofind_file_write`
and `RELEASE autofind_file_write` statements. Removing those pairs in a
throwaway prototype cut a 4-worker fresh index from about 4.0 s to 2.8 s, so
the per-file savepoint overhead was the bottleneck, not the row inserts
themselves. The per-file savepoint exists for failure isolation: a file whose
write raises must not leave partial rows in the shared transaction.

## Change

`_run_extraction_stream` now persists a prepared batch through
`store_results()`. With the option enabled and more than one item in the
batch, it snapshots the stats counters, `timings`, `errors`, the new-path
markers and the pending FTS buffer, opens one `SAVEPOINT autofind_file_batch`,
and calls `store_prepared(..., atomic=False)` for every item without a nested
per-file savepoint. On success the savepoint is released and each item is
reported (progress, checkpoint cadence) exactly as before.

If any item raises (a rejected insert or stale reuse hint), the
batch savepoint is rolled back, the Python-side snapshots are restored
(including the pending FTS rows and vector caches), and the same items are
replayed through the original per-file `store_result()` path. The replay gives
every file its own savepoint and the original error handling, so the final
database state, stats counters, errors and progress reporting match the
default mode; only a failing batch pays for the extra replay. A rollback
failure still raises `FileWriteTransactionLost`. Interrupts, explicit
cancellation and transaction-loss exceptions are propagated rather than
replayed. Callback-bearing and interactive runs retain the per-file path:
otherwise an early progress callback could commit a whole unreported batch
before cancellation, rather than only the last reported checkpoint.

No schema, SQL text, ranking, extraction or result-format change. The flag is
the rollback switch.

## Measured result

Same 20,000-file synthetic text corpus, Windows runtime, hashing-384 embedder
with native hashing, `AUTOFIND_RAW_NEW_PATH=1`, and the RND profile's
`AUTOFIND_FAST_NAME_SLICE=1` / `AUTOFIND_DEFER_SMALL_SNIPPETS=1` in both arms;
alternating off/on runs, three runs per arm:

- 4 workers: median wall time 4.07 s -> 2.89 s (-29%), median `store` timing
  2.86 s -> 1.71 s (-40%).
- 1 worker: median wall time 6.75 s -> 5.48 s (-19%), median `store` timing
  2.50 s -> 1.37 s (-45%).
- All 20,000 files indexed, zero failures. Full-corpus parity fingerprint
  (file rows by path, chunks, packed text blobs, vectors, symbols, FTS rows,
  meta except the revision counter) was equal between arms; the persisted
  `bm25_content_revision` exists in both.
- Process-tree peak RSS while indexing: 321.3 MiB off vs 318.8 MiB on; parent
  working set 84.1 vs 85.6 MiB. Index file size was 13.6 vs 14.4 MiB in the
  watched pair and 14.1-15.1 vs 15.2 MiB across the timing runs (about 0-8%
  larger, page-allocation order differs with batched transactions).

This is a fresh and changed-file write-path win on one synthetic text corpus
and Windows runtime; unchanged re-index runs perform no writes and are
unaffected.

## Verification and rollback

Affected tests: `tests/test_batch_file_writes.py` (fresh parity for 1 and 2
workers, mid-batch trigger failure with default and 2-row FTS batches,
stale-reuse replay) plus 16 indexing, FTS, generation, savepoint, prepared
reuse and parallel-index test files, run both with the flag unset and with
`AUTOFIND_BATCH_FILE_WRITES=1` (92 passed each way). Ruff and mypy pass on the
changed modules. Unset the option (or revert the commit) to restore the
per-file savepoint for every write.
