# Compact file-vector worker messages (experimental)

Set `AUTOFIND_PACKED_VECTOR_IPC=1` before starting an index process to enable.
Default is off; remove the variable (or set it to `0`) to disable. No database
migration, reindex, model change or durability setting is required.

The writer stores only sign bits for a file-level text vector. A worker can
compute those same bits before returning its result, replacing a 384-dimensional
float32 message (1536 bytes) with 48 bytes and its dimension. Image visual vectors
and direct extraction callers remain unchanged. The writer validates dimensions
and packed length before replacing chunks. This can coexist with packed text IPC.

On an isolated Windows synthetic corpus of 6000 short documents and two process
workers, paired runs gave 1.76 -> 1.51 s fresh and 2.585 -> 2.29 s changed indexing.
Process read bytes fell by about 8.9 MB per full pass, matching the removed pipe
payload; this is **IPC**, not measured SSD write reduction. Index contents and
BM25 scores matched by canonical path. File IDs and personal metadata remained
stable within each profile. Peak process-tree RSS was effectively neutral.

A medium multi-chunk control did not establish a speed gain. Leave this opt-in
until larger workload and hardware coverage confirms the default tradeoff.

## Retest with batched prepared writes (Wave 119)

Windows Python 3.13, native hashing, four real spawned worker processes (not
threads), `AUTOFIND_RAW_NEW_PATH`, `AUTOFIND_BATCH_FILE_WRITES`,
`AUTOFIND_BATCH_CONTENT_REVISION`, and `AUTOFIND_PACKED_TEXT_IPC` on in both
arms. Six alternate runs per workload (off/on/on/off/off/on); changed runs
cloned a single seed DB and read the same physical changed paths. Interactive
mode uses the normal UI headroom and below-normal worker priority.

| Workload | Median wall s off -> on | Parent process read bytes off -> on |
| --- | ---: | ---: |
| 8,000 short docs fresh, CLI | 1.223 -> 1.129 (-7.7%) | 20,425,516 -> 8,537,016 |
| 8,000 short docs changed, CLI | 2.265 -> 2.101 (-7.3%) | 20,545,867 -> 8,825,303 |
| 6,000 short docs fresh, interactive | .982 -> .944 (-3.9%) | 14,997,940 -> 6,384,668 |
| 6,000 short docs changed, interactive | 1.880 -> 1.737 (-7.6%) | 16,987,997 -> 8,292,805 |
| 1,000 ~3 KB multi-chunk docs fresh, interactive | .682 -> .531 (noisy baseline) | 5,207,746 -> 3,721,682 |
| 1,000 ~3 KB multi-chunk docs changed, interactive | .834 -> .784 (-6.0%, noisy) | 7,623,735 -> 6,158,151 |

All 36 runs completed without failures. Canonical file metadata, packed
text bytes, vector bits, chunk spans and FTS scores matched exactly by path;
all integrity checks passed. Process-tree peak RSS stayed within about
3.5 MB (not a demonstrated RAM reduction), and write bytes were noisy and
not interpreted as disk savings. Parent read reduction closely matches the
removed float-vector IPC bytes. Keep the explicit IPC mode opt-in; the
existing `AutoFind-RND-IPC.cmd` enables it.

Two additional prototypes were rejected: direct producer-side sign-bit
packing rather than the existing batch adapter was <1% faster on the 8,000
short corpus, and retaining old file-vector rows until conditional UPSERT
only improved changed-text wall time by about 2.5%, with normalized-identical
changes flat and write bytes within ordinary parallel scheduling variation.
Neither justified changing the worker/persistence lifecycle or adding flags.
