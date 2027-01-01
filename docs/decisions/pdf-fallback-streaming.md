# Optional streaming for the minimal PDF fallback

`AUTOFIND_STREAM_PDF_FALLBACK=1` enables bounded groups of decoded operators
in the dependency-free PDF fallback for decompressed streams of at least
1 MiB. The default is off; neither ordinary nor RAM-profile launchers enable
it. PyMuPDF and pypdf paths are unchanged. This does not change parsing
patterns, extraction limits, output text, or the decompressor.

This mode is for unusually dense PDF content streams where the temporary
list of matched byte strings and decoded strings dominates the indexing
peak. The grouping is not a hard process-memory cap: the stream, decoded
text, and downstream index may still be large. Streaming can cost additional
CPU; prefer installing PyMuPDF for normal PDF extraction.

Measured on Windows with one indexing worker and synthetic one-page PDFs,
with the optional PDF libraries deliberately unavailable, four ABBA profiles
for each workload. Four PDFs with 200,000 repeated text operations per
stream reduced fresh peak RSS from 107.1 to 60.9 MiB (43%), at 1.10 to
1.40 seconds (+27%). Four PDFs with 100,000 mixed escaped operators reduced
peak RSS from 87.0 to 63.2 MiB (27%), at 1.205 to 1.33 seconds (+10%).
Changed-file reindexing showed the same memory/time tradeoff. Ordinary long
literals showed only a small memory saving. Installed-reader controls did
not enter this path. All 64 fresh/touch/change/no-op phases produced exact
persisted metadata, text, chunks, vectors and FTS fingerprints, with the
same process I/O counts and database/WAL sizes.
