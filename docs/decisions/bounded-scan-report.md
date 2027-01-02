# Bound skipped sensitive-path report (opt-in)

## Context and decision

The index coordinator previously retained every sensitive-path refusal as a
(path, reason) pair. Its public result only includes the exact count and first
five examples; the remaining entries were never used. Large scans of backup
archives, keystore folders or other sensitive collections could therefore retain
thousands of unused sensitive paths until after the scan and final write.

`AUTOFIND_BOUNDED_SCAN_REPORT=1` keeps the exact integer count and first five
examples in encounter order, with no change to the path allow/deny decisions.
Default remains off while the candidate is evaluated. The scanner accepts an
append-only diagnostic sink; standalone callers can still use their existing
lists and receive every refusal. The bounded sink is used only by `run_index`,
including the final count and examples. No sensitive files are opened to make
this optimization, and no new logging or disk writes are introduced.

## Evidence

Actual Windows indexing, Python 3.13, 160 nested synthetic directories each
containing 250 empty `.pfx` fixtures (not actual keys or private data), one
refused directory, 160 admitted ordinary text files. A separate ignored
folder exercises existing ignore rules. Four fresh runs ABBA, one worker with
`AUTOFIND_COMPACT_SCAN_PATHS=1`, prune enabled. psutil tree WS/USS sampled at
25 ms, elapsed index time excludes corpus generation. All four fingerprints
matched across file rows (excluding run timestamps), stored text, chunks,
vectors and image/symbol data. Fixed recency clock gave exact ranked scores and
IDs. Each run reported 40,001 refusals, exact first five examples, indexed 160,
zero failures.

| Metric | Baseline | Candidate |
| --- | ---: | ---: |
| Peak tree WS (MiB) | 69.95 | 55.75 (-20.3%) |
| Peak tree USS (MiB) | 49.58 | 35.33 (-28.7%) |
| Scan elapsed (s) | .577 | .506 (-12.3%) |
| Full index elapsed (s) | .639 | .566 (-11.4%) |

This targets a refusal-heavy corpus; ordinary scans with few or no blocked paths
should not expect these savings. The actual savings depend on path lengths and
number of refusals. The policy and public report do not change; the memory bound
applies only to coordinator diagnostics, not the general scanner API.

Control corpus: 2,400 admitted plain text files with zero refusals, same
ABBA procedure and exact persisted and ranked outputs. Peak WS 62.83->62.88
MiB and USS 42.18->42.22 MiB, elapsed 0.643->0.643s: effectively neutral.
