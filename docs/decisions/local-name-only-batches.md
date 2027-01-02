# Optional local preparation for a proven name-only indexing queue

Set AUTOFIND_LOCAL_NAME_ONLY_BATCHES=1 to test this feature. Default off.
A metadata-only (other) file yields its name-only payload without reading the
contents or using the extractor's model. Starting two Windows processes and
sending every empty payload back through IPC can cost more than writing it.

Select the worker policy from the usual 1,000-entry preview. Only if the
entire preview is name-only, extend it until the source is exhausted,
encountering content, reaching 4,096 entries or reaching an estimated 2 MiB
of retained Python object sizes (one disqualifying lookahead item may also be
retained). Only exhaustion with every pending entry name-only enables the
ready-Future route. A content or budget disqualifier stays in the queue, and
the existing worker policy processes the whole run. Single-worker, no-op
and automatically sequential runs do not benefit.

Ready Futures use the same bounded completion scheduler, snapshot checks,
per-file savepoints, checkpoint cadence, cancellation, progress and pool
recovery. No schema, extraction classification or query algorithm changes.

## Measured result (final bounded proof version)

Windows, real IndexJob, two configured workers, hashing, 4,096 generated
media-suffix files and one synthetic privacy exclusion, four interleaved runs
per arm on fresh homes. Re-indexed the same 256 modified files, then no changes.

| Stage | Baseline | Local-only |
|---|---:|---:|
| First index wall | 685.8 ms | 376.8 ms |
| First peak process-tree working set | 162.2 MiB | 59.2 MiB |
| First process count (including parent) | 3 | 1 |
| Changed wall | 439.4 ms | 135.1 ms |
| Changed peak tree | 168.1 MiB | 64.4 MiB |
| No change wall | 119.4 ms | 119.8 ms |

Logical persisted tables, exact payload of four selected search queries and
privacy exclusion matched across the eight arms; existing IDs remained
identical across changed and unchanged runs in each index. Initial row ID
allocation is not byte-for-byte identical between independently built
parallel indexes. The benchmark reports raw ID signatures separately.
This is indexing-tree memory, not whole desktop idle RSS.

## Why mixed operation is deliberately rejected

A first, broader prototype made all-other batches ready ahead of content
worker batches. Mixed indexing of 4,096 media plus 1,024 text files produced
the same logical rows, text blobs, chunks, symbols, vector bits and FTS
matches, but one fuzzy/semantic RRF result list differed in its lower ranks.
Do not enable that mixed route. Diagnostic A/A replay with the option off
also exhibited this exact variation in 2 of 6 baseline fresh indexes:
media000016 retained its exact name hit and first-ranked neighbors, but
report000523 and report000596 swapped RRF positions 0.232273 and 0.228134.
The raw ID signatures varied in all six runs. Hence fresh mixed search
order is not generally deterministic even before this change. The final
bounded proof keeps the old process pool for mixed runs; its mixed strict
A/B can also surface the baseline rank variance, so no mixed speedup or
universal fresh ranking-parity claim is made. Do not silently normalize
away result order or scores.

Reproduce with tools/bench_local_name_only.py: default media-only ABBA;
--mixed for strict mixed fallback diagnostics, which deliberately fails on a
result-order discrepancy. All files are generated in fresh temporary roots.

24 focused tests passed, including real IndexJob cancellation and durable
ID-preserving resume in both modes, queue bound/late content, privacy,
snapshot mismatch, mixed worker recovery and checkpoint pruning suppression.
