# Resolve privacy rules once per directory listing

Scandir already resolves the parent path. Rechecking its components and all
fragment prefixes on each child repeats work for siblings. Bind those checks
to this one listing, not to a process-wide path cache. A filename gate rejects
definite misses; canonical ordered glob predicates still decide every possible
match. Keep directory > filename > fragment precedence, enabled categories,
and the exact reason. Non-basenames and link targets use the full-path policy.
Nothing changes in extraction, the database schema, checkpoints or cancellation.

## Windows measurements

`python tools/bench_scanner_privacy.py` compares the checked-out scanner to
12baded using the real GUI IndexJob (no personal profile). 4,096 generated
media/text/code files in 64 directories; hashing, one worker, OS-cached input.
Four alternating measurements per arm after warm-up. Repeating the test with
`--positive` adds 96 excluded synthetic files. Values are median milliseconds.

| Stage | Ordinary directory: before / after | 96 excluded: before / after |
|---|---:|---:|
| Walk only | 80.2 / 63.7 | 73.3 / 57.8 |
| Fresh index, end to end | 626.8 / 587.7 | 592.5 / 538.7 |
| 586 files changed | 234.7 / 216.9 | 224.4 / 199.2 |
| No change | 109.7 / 89.2 | 106.9 / 89.0 |

First indexing improved 6% and 9% in these runs; an earlier ordinary run
showed 4.6%. OCR, cold mechanical disks and total application memory are not
measured here. A prototype with directory binding alone accelerated the walk
but did not establish a fresh-index improvement. The negative filename filter
is part of the measured change.

Every arm compared scanner membership, stats, ordered row IDs and
metadata, chunk and packed-text bytes, vector bits, symbols, invoice FTS rows
and four search results (all returned hit fields, order, counts and facets).
Queries use the stable FTS ranker to exclude an asynchronous BM25 warm-up race.
Cancellation and last-committed-checkpoint behavior are tested separately by
`test_index_cancel_api.py` and `test_rearch_index_pipeline.py`.
