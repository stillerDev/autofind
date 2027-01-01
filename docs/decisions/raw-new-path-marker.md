# Optional raw keys for the new-path insert marker

Set `AUTOFIND_RAW_NEW_PATH=1` before creating a writable `Store` to keep the
indexer's proven-new path marker under the exact path string instead of calling
`os.path.normcase` on every `mark_new` / `is_new` / `end_new` operation. Default
is off.

## Hypothesis and baseline

A fresh 20,000-file text index calls the new-path marker several times per
file (decide, preparation, persistence, cleanup). On Windows each call runs
`os.path.normcase` through `LCMapStringEx`; single-worker profiling attributed
about 0.27 s of a 10 s run to those calls. The marker is only a performance hint
for the fresh-insert fast path, not a correctness authority.

## Change

With the option enabled, the marker set stores `str(path)` verbatim. An exact
same-spelling lookup keeps the fresh-insert fast path; a differently cased
spelling misses the hint and falls back to the existing database conflict
check, which remains authoritative. No schema, SQL, WAL durability, batching or
result format changes.

## Measured result

Same 20,000-file synthetic text corpus, runtime, hashing-384 embedder and fresh
index in both arms; ABBA order:

- 4 workers, six runs per arm: median wall time 4.10 s -> 4.00 s (-2.4%);
  median `store` timing 2.9 s -> 2.8 s. All 20,000 files indexed, zero failures.
- 1 worker, four runs per arm: median wall time 7.2 s -> 7.0 s (-2.8%);
  median `store` timing 2.5 s -> 2.4 s.
- Logical persisted content matched the default arm in the parity test: same
  file row metadata, chunk/text hash, extracted text, FTS postings and stats.

This is a small, workload-specific write-path win on one Windows CPU corpus;
it does not change OCR, extraction or repeated-scan throughput (unchanged files
do not use the new-path marker).

## Verification and rollback

Affected tests: `tests/test_raw_new_path_marker.py` plus 53 indexing, store,
prepared-reference, atomicity, generation and scan test files (246 passed).
Ruff and mypy pass on the changed module. Unset the option (or revert the
commit) to restore normcased marker keys.
