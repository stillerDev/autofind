# Stream the startup doctor's random text sample

The integrity check still runs SQLite quick_check, checks orphan chunks,
textless chunks and dangling text references, and samples plaintext text
hashes uniformly without replacement. Sealed rows retain the existing skip
behavior, and the first digest/decompression failure still identifies its hash.

Previously ORDER BY RANDOM() selected full file_texts rows and fetchall()
retained up to twenty compressed blobs while inflating complete documents.
Those one-time inflations also admitted blocks to the shared snippet cache.
Now rank rowids only (SQLite uses the covering file_texts primary-key index),
then fetch, verify and release one BLOB at a time in the selected order.
A read transaction pins the sample through concurrent index writes. Do not
admit verification blocks to the shared cache. The transaction is released
even on errors. This keeps diagnostics exact, rather than reducing the sample.

## Measurements

Windows Python 3.13, tools/bench_doctor_sample.py: a temporary SQLite index with
48 records, 512 KiB pseudorandom ASCII text per record (20,709,376-byte SQLite
file), linked file rows and chunks, 20 sampled texts. Three paired seeds,
six fresh processes in ABBAAB order. Timed the complete self_test, including
the unchanged quick_check and structural SQL checks. Source hash order equals
physical rowid order in the fixture; seeded random scores ensure identical
sample selection in both plans.

| Metric (median) | Previous | Streamed |
| --- | ---: | ---: |
| Full self_test time | 127.07 ms | 85.22 ms |
| Process peak working set | 62.85 MiB | 51.22 MiB |
| Peak growth from pre-check working set | 15.07 MiB | 3.54 MiB |
| Post-check working set | 53.02 MiB | 49.11 MiB |
| Newly retained decoded blocks | 256 | 0 |

All three pairs checked the same twenty hashes in exactly the same order and
returned identical diagnostic reports. This is a startup diagnostic micro-
workload, not a claim about the full application's peak on a real library.
On highly compressible texts, savings may be smaller. The read transaction
holds a WAL snapshot until the hashes finish; a concurrent writer can commit
(as verified by regression), but WAL truncation may be deferred. Full-page
quick_check still runs; long-running integrity maintenance is not hidden.

Regression tests cover random selection and sample size, legacy/split Unicode
text, sealed-row skipping, block-cache isolation, concurrent BLOB replacement,
malformed compressed data, and rollback on verification error.
