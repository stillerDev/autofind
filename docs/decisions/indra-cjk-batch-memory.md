# Optional bounded CJK recognizer batches

Set `AUTOFIND_BOUNDED_INDRA_CJK_BATCH=1` before an indexing process to
limit Indra's CJK recognizer batch area to 8192 padded columns across rows.
Default is off. Base, RTL, and other recognizers keep their existing batching;
no model files, thresholds, OCR routing, search schema, or database migration
change.

Each original width batch is split only along its row dimension. Every
sub-batch retains the original padded width and per-row width metadata, so
its input pixels and padding exactly match the original rows. Results are
returned in original row order. This avoids changing the padding context
merely to reduce memory. The area limit is not a hard process-memory cap;
model weights, source image, detector, other recognizers and index data still
contribute to total process memory.

Measured on Windows with the pinned Indra CPU model pack, synthetic 64-line
Latin/CJK screenshots and existing bounded grayscale/crop modes enabled in
both arms. Direct recognizer tests with legacy padded widths 1208, 1800 and
2400 preserved text and per-line confidence exactly. Uniform-width mixed-page
peak working set fell from 1545.3 to 449.8 MiB (-71%); the varied-width control
fell from 1010.4 to 449.5 MiB (-56%). A Latin-only control never entered the CJK
path and its peak was unchanged. In a separate full-index ABBA on one mixed
4400x3400 screenshot with OpenBLAS/OMP threads fixed to two in both arms,
peak working set was 1710.2 versus 578.6 MiB (-66%), with identical persisted
OCR text, thumbnail, hashes, chunk spans and vectors. Indexing wall time was
9.50 versus 9.08 seconds on that run. The varied-width full-index control
fell from 1158.5 to 587.2 MiB (-49%), and the ordinary grayscale/crop profile
fell from 1773.9 to 802.0 MiB (-55%) for the original mixed page, with exact
persisted outputs. Ordinary wall time was 10.29 versus 10.55 seconds. Broader
timing was noisy, so no general speedup is claimed.

Keep this opt-in because different runtime/model builds can execute different
batch-shaped kernels. Exact confidence was observed for the pinned CPU pack
on these tested workloads; this is not a universal bitwise guarantee for every
future model or platform.
The explicit AutoFind-RND-RAM.cmd profile enables this option with the pinned tested runtime. Other launchers keep it off; the default is unchanged.
