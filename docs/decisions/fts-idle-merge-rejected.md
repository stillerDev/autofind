# Rejected: make FTS5 automerge explicit and merge during idle

**Decision:** keep SQLite's existing FTS5 automerge/optimize behavior. No
application flag, background task, schema/config migration or production
database change accompanies this experiment.

## Hypothesis

Incremental FTS5 merging in idle windows might reduce write amplification
and avoid one long optimization transaction. SQLite documents positive
merge page budgets, the total_changes test for whether work occurred, and
the negative-first/positive-continuation sequence for splitting full optimize:
https://sqlite.org/fts5.html#the_merge_command

The FTS automerge configuration is persistent. Delaying merges also leaves
deleted postings on disk for longer under normal contentless-delete behavior.
A production policy would need privacy purge/seal coordination, writer
admission, cancellation, crash-safe config restoration and bounded scheduling.
Do not add those complications without a measured benefit.

## Actual Store benchmark

Windows SQLite 3.50.4, WAL with ordinary synchronous=NORMAL, no unsafe
durability adjustments. The script constructs synthetic documents in
memory and passes them through AutoFind's real file savepoints,
upsert_prepared_file, replace_chunks with hashing vectors, and drop_file.
It deliberately does not open real files, profiles, or the user's watcher.
Initial 10,000 docs in groups of 256 commits, then a deterministic interleaved
mixture of 2,500 deletes, 3,000 updates and 500 inserts in groups of 32
operations (8,000 final docs). A separate read-only connection continuously
executes six representative cold FTS/BM25 queries. Initial and mixed commit
latencies include preparation and persistence.

- Baseline: default automerge=4, normal crisismerge behavior, one optimize.
- Candidate: automerge=0, same crisismerge behavior, positive 64-page merge
  after every eight writer transactions, including no-op idle calls. At
  final compaction use one negative 64-page start then positive continuations
  until no work; restore automerge=4, issue optimize to ensure all debt is
  paid. Both arms then release readers, checkpoint/truncate, VACUUM and
  checkpoint again, matching the substantive deep-compact operations.

ABBA with two independent fresh temporary databases per arm, no retained
database or WAL beyond each arm. DB+WAL budget 45 MiB with additional
headroom for VACUUM. Peak observed DB+WAL about 20.4 MB, well within budget.
Do not compare just postponed work. Process write bytes below are the
Windows process I/O transfer counters, not a physical NAND-write counter;
they include all Store and SQLite temporary/transaction writes, not just
FTS shadow pages.

| Metric, median | Default | Idle-merge candidate |
|---|---:|---:|
| Total process writes, incl. final compaction | 1,499,711,444 B | 1,515,555,004 B |
| Cumulative writes after mixed mutations | 1,477,255,492 B | 1,492,535,308 B |
| Final DB after VACUUM | 8,007,680 B | 8,028,160 B |
| Peak observed DB+WAL | 20,439,736 B | 18,559,568 B |
| Total wall | 7,808.0 ms | 7,757.2 ms |
| Mixed write-batch p95 | 39.66 ms | 38.52 ms |
| Mixed reader p95 | 6.10 ms | 6.07 ms |
| Idle reader p95 | 4.42 ms | 5.49 ms |
| Compaction per-step p95 | 49.44 ms | 18.70 ms |
| FTS segments after fresh / mixed / final | 4 / 5 / 1 | 13 / 10 / 1 |
| FTS data bytes after mixed writes | 2,056,146 B | 2,259,542 B |
| FTS data bytes after final compaction | 1,928,711 B | 1,928,739 B |

The candidate did split the compaction into smaller transactions (ten
steps versus one), and peak combined DB+WAL decreased 9.2%. But total
writes increased 1.06%, the final index was slightly larger, active reader
p95 was essentially unchanged and idle reader p95 increased. The candidate
also retained twice as many FTS segments after mixed mutations. The wall
difference is below 1%; no speedup claimed. This is not a storage or indexing
win for this workload.

## Correctness

All four 10k arms matched exactly on file IDs/metadata/digests, packed text,
chunk spans, vectors, FTS vocabulary counts and all rowid/BM25 scores for
six queries plus the real Store.bm25 top-32 order. Logical fingerprint
before and after full compaction matched in each arm, both reached one
segment, restored automerge=4 and passed FTS and SQLite integrity checks.
Physical database page placement is not byte-for-byte identical (see size).
No read errors occurred. The separate 128-document smoke pinned a reader,
partially merged and rolled back (eight segment structure and exact
fingerprint restored), then committed a merge to one segment without
changing the open reader's result. The existing five deep-compact tests
also passed, including optimize failure and rollback.

Reproduce: python tools/bench_fts_idle_merge.py --docs 10000 --order 0110.
For a tiny functional smoke: --docs 256 --order 01; for rollback and pinned\nreader validation: --rollback-smoke. The test only creates
fresh temporary profiles; this is a rejected research path, not a command
for a personal database. No deliberate WAL race reproduction was performed.
