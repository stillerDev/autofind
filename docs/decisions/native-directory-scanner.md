# Optional packed Windows directory scanner (ABI 1)

AUTOFIND_NATIVE_SCANNER=1 enables this experimental path; default off.
The original engine used standard FindFirstFileW / FindNextFileW; the
subsequent Basic-only optimization and its measurements are documented in
[native-scanner-basic.md](native-scanner-basic.md). Both use the process's
normal Windows access checks (no raw volume reads, MFT, USN, driver,
administrator access, remote service, or content extraction).

## Architecture and boundaries

The Windows CPython scandir already has native find-data; the improvement
here is compact retained metadata, not fewer filesystem system calls.
Instead of retaining an os.DirEntry object and its path/stat objects for a
whole wide directory, Rust stores 24-byte fixed-width records and a
contiguous UTF-8 name blob. Each record contains raw FILETIME, size, offset,
length and ordinary attributes. UTF-16 names must convert strictly (lone
surrogates force fallback). Data is never returned before complete
enumeration and validation. Native allocation is bounded to one million
rows / 96 MiB of logical records plus names. Rust vectors can reserve extra
capacity; this is not a hard process RSS cap.

The original scandir cursor is opened first and its first 512 entries are
retained. A smaller directory uses the existing Python listing. For a wide
directory the native scanner opens a second cursor, so the prefix is
enumerated twice; no syscall-reduction claim. The native prefix must match
all retained names in order, cached attributes, sizes and exact float
mtimes. If a mismatch, unsupported attribute (including any reparse point,
offline/cloud or device attribute), invalid UTF-16/UTF-8, remote/non-fixed
or special path, enumeration/allocation error, missing/bad DLL or ABI occurs,
consume the original scandir cursor with its original prefix. Cancellation
propagates rather than triggering fallback. Native and Python handles close
even on error and cancellation. The native engine never follows links or
opens file contents. The existing ignore manifest pass (before yielding even
one child), privacy matcher, junction/symlink target checks in fallback,
directory traversal order, classification, snapshot recheck and prune
policy remain authoritative. FILETIME converts via split seconds and
nanoseconds, verified bit-exact against Windows DirEntry.stat.

Native poll calls visit at most 64 raw directory entries, and the Python
validation/manifest/prefix/output passes also check cancellation at bounded
groups. An already blocked individual Windows call cannot be interrupted.

## Windows measurements, 8,192 generated files

Actual IndexJob with one worker, hashing, 1,024 small text documents and
7,168 media/unknown-extension records. One ignored file and one synthetic
privacy refusal per root. Each arm uses a fresh temporary profile. Two
alternating measurements per arm, same physical generated corpus within a
scenario. Exact ordered manifest (including path, kind, size, float mtime,
privacy reasons/errors), persisted rows/IDs, packed texts, chunks, symbols,
file-vector bits, FTS matches and four full search payloads. The no-op
second index skipped all 8,192 entries without re-indexing.

| Flat directory | Legacy | Packed native |
|---|---:|---:|
| Walk wall | 54.18 ms | 55.45 ms |
| Python allocations peak during walk (tracemalloc) | 8.86 MiB | 1.95 MiB |
| Walk tree WS | 53.08 MiB | 49.70 MiB |
| Walk tree USS | 34.00 MiB | 30.45 MiB |
| First IndexJob wall | 892.17 ms | 789.95 ms |
| First IndexJob tree WS | 69.76 MiB | 61.69 MiB |
| First IndexJob tree USS | 48.88 MiB | 40.64 MiB |
| No-op IndexJob wall | 111.90 ms | 115.12 ms |

Python scan allocation peak fell about 78%; actual first-job tree WS fell
about 12% and USS about 17%. Raw walk did not speed up. First-job wall was
11% lower here, but the scanner stage itself was flat and storage/read
timings varied, so do not attribute that to native enumeration or claim a
general speedup. Tracemalloc excludes Rust allocations; real tree
measurements include them.

Nested control (32 x 256 entries): no native opens in the final 512-row
threshold; exact output, Python allocation peak 1.93 MiB both, first-job
tree WS 62.24 -> 62.48 MiB and USS 41.21 -> 41.45 MiB. Initial experiment
using a 128-row threshold was 22% slower on 24 x 256 children, due to opening
a second cursor for every small directory; that threshold was rejected.

Reproduce: python tools/bench_native_scanner.py --order 0110 (flat),
python tools/bench_native_scanner.py --nested --order 0110 (nested).

## Build and verification

native/scanner/scanner.rs is a dependency-free Windows Rust cdylib; locally
built x86_64-pc-windows-msvc with rustc 1.99.1 and /Brepro. Verify the SHA256
from af_scan.sha256 beside the DLL before loading; missing or incompatible
DLL falls back. It is not yet a bundled PyInstaller dependency.

Tests include exact signed and fractional timestamps and Unicode ordered
names, wide/nested walk, late ignore policy, compact scan paths, all-or-none
prefix mismatch and malformed payload fallback, cancellation/handle cleanup,
real reparse-point fallback incl. link-target privacy, and zero unnecessary
re-index on opening a legacy metadata index. Small/remote/special paths and
flag-off uses existing scanner. No claim is made for cold mechanical disks,
mixed OCR CPU or the total desktop idle memory.
