# Optional retention of identical large prepared non-text blobs

Set `AUTOFIND_RETAIN_VERIFIED_BLOB=1` before opening a writable Store.
Default: off. This is a write-amplification optimization, not a new codec,
index format, ranking change, or guarantee of shorter indexing time.

## Change

An ordinary changed code/archive/Office/PDF document can have different
raw bytes while yielding the same extracted normalized document (for example,
CRLF to LF, or ZIP metadata only). Normally the old unreferenced packed text
is deleted and reinserted. Keep the existing blob only when the old content
hash matches the prepared hash and SQL verifies the entire stored `raw_len`,
`block_size`, `offsets`, and `data` tuple equals the prepared one. The proof
occurs inside the file savepoint after chunk/FTS/vector cleanup, immediately
before garbage collection. Keep the normal insert (which still repairs a
missing blob), chunk rows, postings, document date receipts, vectors and
symbols. Shared content keeps its original reference protection.

Limit the optional proof to compressed payloads of at least 4096 bytes:
smaller blobs did not show a reliable latency improvement. Force, sealed,
image and ordinary text paths retain their existing policy. A legacy,
corrupt, or missing blob follows the normal rewrite, never a hash-only reuse.
No database migration. Toggling the flag restores the previous behavior.

## Evidence

Windows, isolated Python 3.13 native hashing, one worker, normal WAL, same
`commit_every=10` and existing `RAW_NEW_PATH`, `BATCH_FILE_WRITES`, and
`BATCH_CONTENT_REVISION` options enabled in both arms. Every changed run
cloned the same already committed seed DB, using exactly the same changed
physical source paths, timestamps and processing order. Three alternate runs
per arm (off/on/on/off/off/on); observed commits at identical file counts.

| Workload | Process write bytes off -> on | WAL bytes off -> on | Median wall s off -> on |
| --- | ---: | ---: | ---: |
| 60 ~77 KB code files, CRLF -> LF | 65,787,868 -> 57,010,564 (-13.3%) | 8,923,952 -> 7,366,592 | .970 -> .985 |
| 60 ZIP files, metadata-only change | 59,333,684 -> 49,817,228 (-16.0%) | 10,806,792 -> 8,647,912 | .958 -> .962 |
| 60 code files, genuinely changed normalized content | 65,857,680 -> 65,857,680 | 8,932,192 -> 8,932,192 | 1.002 -> 1.020 |
| 400 small code files, normalized text unchanged | 12,655,904 -> 12,655,904 | 1,594,472 -> 1,594,472 | .122 -> .121 |
| 60 fresh code files | 25,625,640 -> 25,625,640 | not measured | .857 -> .875 |

Write metrics are process-issued Windows I/O including Store close, not SSD
physical writes or lifespan estimates. Final DB sizes matched in each pair.
All no-op reindexes issued 0 write bytes. Timings are neutral/noisy; the
measured benefit is reduced write amplification on large identical documents,
not general indexing acceleration or lower index size. The threshold avoids
the redundant SQL proof for sub-page data.

Exact per-corpus fingerprints include full persisted packed bytes, file IDs,
metadata except indexed-at/revision time tokens, chunk IDs/offsets, FTS match
scores, vector bits, symbol rows, notes and pins. All integrity checks passed;
all source files indexed, no failures. The tests additionally cover shared
content, legacy/corrupt/missing blobs, forced rewrite, sealed encryption,
failed savepoint rollback, and a concurrent reader's committed snapshot.

Rejected neighboring prototypes: the fused INSERT/SELECT directory lookup
was slower on an 8000-file corpus; an opt-in directory ID cache scoped to a
batch had only about 1–2% total wall saving after robust trigger checking,
not enough to justify the extra lifecycle state. Neither was shipped.
