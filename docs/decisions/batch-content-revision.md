# Optional one content-revision marker write per transaction

Set `AUTOFIND_BATCH_CONTENT_REVISION=1` before opening a writable `Store` to
defer `bm25_content_revision` updates made by `replace_chunks` / `drop_file`
and write the marker once per transaction (at commit, or before a `Store`
reader reads it). Default is off.

## Hypothesis and baseline

Every `replace_chunks` call executed a `meta` UPSERT that increments
`bm25_content_revision`. On a fresh 20,000-file index that is 20,000 extra
`execute` calls and 20,000 B-tree writes on the writer's critical path, after
the per-file savepoint overhead was removed in wave 116 (fresh 4-worker index
2.89 s, `store` 1.72 s). A prototype that removed the writes entirely measured
about 0.13-0.19 s per fresh index; the marker only needs to change once per
committed transaction because other connections cannot see uncommitted rows.

## Change

With the option enabled, `_advance_bm25_content_revision` marks
`_content_revision_dirty` instead of executing SQL when a transaction is
open. `_flush_content_revision` performs the same monotonic UPSERT once:
from `_commit_transaction` (inside the transaction, before `finish_batch` and
`commit`), and before any `Store` read of the marker (`get_meta`,
`_chunks_fingerprint`, the BM25 sidecar cache key). `rollback` clears the
dirty flag, so a rolled-back transaction leaves the marker unchanged. A
savepoint rollback inside a committed transaction may advance the marker
without a surviving chunk change; the marker is only a change token, so an
extra advance invalidates caches but cannot make stale data look current.
If a read flushes an earlier file's pending revision inside a later rejected
savepoint, both per-file and batched rollback retain that earlier obligation;
otherwise the rolled-back SQL marker could leave a committed content change
with the old cache key. A failed marker UPSERT also leaves the obligation set
until a retry succeeds or the transaction is rolled back.
`_refresh_empty_name_only` keeps its immediate write, and the default
(flag-off) path is unchanged.

## Measured result

Same 20,000-file synthetic text corpus, Windows runtime, hashing-384 embedder
with native hashing, `AUTOFIND_RAW_NEW_PATH=1`, `AUTOFIND_BATCH_FILE_WRITES=1`,
`AUTOFIND_FAST_NAME_SLICE=1`, `AUTOFIND_DEFER_SMALL_SNIPPETS=1` in both arms;
alternating off/on runs, three runs per arm:

- 4 workers: median wall time 2.90 s -> 2.76 s (-4.6%), median `store` timing
  1.73 s -> 1.62 s (-6%).
- 1 worker: median wall time 5.47 s -> 5.41 s (-1.2%), median `store` timing
  1.36 s -> 1.28 s (-5.6%).
- All 20,000 files indexed, zero failures. Full-corpus parity fingerprint
  (file rows, chunks, packed text, vectors, symbols, FTS rows, meta except the
  revision counter) was equal between arms; the revision marker exists and
  advanced in both.

The gain is small and write-path specific; single-worker wall time is mostly
extraction, so the store saving shows up there only partially.

## Verification and rollback

Affected tests: `tests/test_batch_content_revision.py` (per-transaction write
count, reader flush, rollback, savepoint over-advance, index parity) plus the
revision, fingerprint, BM25 cache, generation, packed-content, name-only and
cache test files run with both batch flags enabled (71 passed), and the full
suite with defaults (flags off). `tests/test_name_only_metadata_refresh.py`
now reads the marker through `Store.get_meta` so the same assertion holds in
both modes. Ruff and mypy pass on the changed module. Unset the option (or
revert the commit) to restore the immediate per-change marker write.
