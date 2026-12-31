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
