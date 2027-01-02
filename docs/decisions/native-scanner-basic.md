# Use FindFirstFileExW Basic within the optional packed scanner

Existing AUTOFIND_NATIVE_SCANNER=1 only; no new user setting. Keep the
512-entry hybrid threshold, ordinary fixed-drive restrictions, all-or-none
buffer validation, full prefix comparison against the still-open legacy
cursor, ignore/privacy and reparse/link fallback, and cancellation checkpoints.

Windows documents FindExInfoBasic as omitting the alternate short filename
and FIND_FIRST_EX_LARGE_FETCH as a larger query buffer hint:
https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-findfirstfileexw
https://learn.microsoft.com/en-us/windows/win32/api/minwinbase/ne-minwinbase-findex_info_levels
The scanner does not need DOS alternate names. We measure the actual API
rather than assume that either hint reduces kernel calls or speeds every FS.

For the winning Basic-only method, if the first open fails, zero the
indeterminate find-data and open using the preceding FindFirstFileW path.
If a full enumeration fails or its legacy prefix disagrees, the original
Python cursor remains authoritative. No changes to wildcard, search
operation, attributes, fixed-drive scope or other security filters. Do not
use FIND_FIRST_EX_ON_DISK_ENTRIES_ONLY: it changes which files are visible.
The Windows APIs do not promise sorted enumeration; exact full static
manifest comparisons and the existing runtime prefix guard are retained,
not a new guarantee under concurrent filesystem changes.

## Native API screening on Windows

Temporary probe DLL compiled from W127 0589a9c with only the opening API
selectable. Native method times exclude Python copy/validation; the second
column includes those; hybrid walk includes the existing duplicate prefix,
validation, path/privacy/ignore/classification and streaming output. Six
forward/reverse interleaved runs per method, identical static synthetic
directories, warm OS caches, no real user folders.

| Method | 8,192 raw ms | 8,192 validated ms | 8,192 hybrid ms | 20,480 raw ms | 20,480 validated ms | 20,480 hybrid ms |
|---|---:|---:|---:|---:|---:|---:|
| FindFirstFileW | 10.31 | 12.45 | 44.60 | 22.36 | 26.44 | 98.31 |
| Ex Basic | 3.60 | 5.72 | 39.24 | 7.79 | 12.99 | 83.23 |
| Ex Standard + LargeFetch | 10.33 | 12.74 | 43.95 | 23.65 | 28.07 | 98.86 |
| Ex Basic + LargeFetch | 4.22 | 6.51 | 40.05 | 9.46 | 13.89 | 85.86 |

Basic alone wins. At 20,480 records raw native enumeration is 65.2%
faster by elapsed-time reduction (2.87x throughput); validated listing
reduces time by 50.9% and whole hybrid walk by 15.3%. LargeFetch is not
enabled because it did not improve this workload. No hardware syscall
count or 8.3 volume policy was measured.

## Actual IndexJob ABBA (one worker)

20,480 generated files, 2,560 text and 17,920 media/unknown-extension
records, one synthetic privacy exclusion, one ignore manifest. Only the
native opening API changed; both arms enable the packed scanner. Two
fresh runs per arm in ABBA order, exact ordered manifest and persistent
file IDs, metadata, chunk/packed text, vector bits, FTS matches and four
full search payloads. Every wide-list prefix was accepted, no-op skipped
all unchanged files.

| Metric | FindFirstFileW | Ex Basic |
|---|---:|---:|
| Hybrid walk (process-sampled) | 117.90 ms | 100.22 ms |
| First IndexJob | 1,945.22 ms | 1,802.42 ms |
| No-op IndexJob | 279.96 ms | 254.63 ms |
| First job tree WS | 70.75 MiB | 70.68 MiB |
| First job tree USS | 49.77 MiB | 49.72 MiB |

First index 7.3% lower wall; no-op 9.0% lower. No additional RAM reduction.
This is representative wide-folder metadata/text work, not a speed claim
for OCR, cold mechanical disks, remote/special filesystems, or all apps.
Nested 32 x 256 control: no native attempts in any arm, exact outputs,
neutral memory and ordinary timing variance (walk +11%, first -4%);
the changed API never ran there.

All four methods' packed bytes, full static manifests, timestamps and
guarded fallback matched. Each rejected the real reparse/symlink control,
invalid method fell back to the entire legacy cursor, and cancellation
after bounded native polling propagated and closed each handle. The
final production Basic-only DLL additionally passed 38 focused scanner,
privacy/ignore, compact-path, cancellation and legacy-mtime re-index
tests. Rust DLL SHA is reproducible with the existing /Brepro build.

Reproduce the four variants: python tools/bench_scan_ex.py. It builds a
temporary DLL from the historical W127 scanner source and deletes it
after all isolated children exit. No installed scanner is modified.
