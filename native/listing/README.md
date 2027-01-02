# Optional native packed listing selector (ABI 1)

The same library also exports an independently gated [filename-tab matcher](../../docs/decisions/native-tab-masks.md).

Default OFF. Set AUTOFIND_NATIVE_LISTING=1 to enable the exact Rust selector
for broad filter-only best-sort pages and large size/date cutoff-tie groups.
No migration, persistent index, cache or scoring change is introduced. It
keeps only the selected k path keys in a max-heap and borrows the existing
packed UTF-8 bytes and offsets (including unaligned mmap-sidecar offsets).
The candidate ordinal breaks identical path keys exactly as Python's stable
sort. Trailing NULs are removed as in the original path accessor.

The kernel is used only for actual NameIndex objects, contiguous native
int64 position arrays, at least 4,096 candidates, k <= 131,072, and k < n/4.
Numeric sort still partitions the numeric column in NumPy, sorts all better
rows canonically and delegates only the cutoff tie; strict UTF-8 validation
falls back to Python for surrogatepass or malformed encodings. Missing DLL,
checksum mismatch, ABI mismatch, unsupported shape/layout, invalid offset or
position, and allocation failure use the established Python selector.

### Measured on Windows, 60,000 synthetic indexed metadata rows

The corpus uses 120 directories, mixed ASCII/Cyrillic/CJK/emoji names,
repeated names and deliberately heavy numeric ties, plus usage and pins.
Actual Store and loopback HTTP; response cache cleared per request, name
index warm. AUTOFIND_FAST_NAME_SLICE=1 in both arms. Four off/on pairs in
ABBA order per query (45 cases, 180 exact payload comparisons, excluding
timing field ms; 104 successful native selector calls). Direct timings
are median milliseconds for the whole selector, not full search:

| Direct selector (60k rows) | Python ms | Native ms |
| --- | ---: | ---: |
| best top 512 | 24.763 | 1.136 |
| largest top 512 | 39.104 | 2.283 |
| oldest top 512 | 34.303 | 2.913 |

| HTTP query, limit 17 | Python ms | Native ms |
| --- | ---: | ---: |
| ext:py sort:best first page | 24.425 | 8.145 |
| ext:py sort:oldest first page | 32.232 | 8.626 |
| ext:py sort:largest first page | 29.861 | 8.029 |
| ext:py sort:best offset 600 | 25.936 | 9.754 |
| type:text sort:best first page | 14.378 | 5.920 |
| type:image sort:best first page | 8.737 | 5.922 |

Newest/name sort, narrow scopes, missing queries and ordinary ranked name
search controls did not use this selector. This is a deliberately
tie-heavy synthetic benchmark, not a speedup claim for all queries,
all corpora, default configurations, or actual image-vector search. No
operating-system RAM reduction claim is made. The kernel holds O(k) native
heap entries plus a k-element result instead of Python heap key copies.

### Build and tests

Built with local rustc 1.99.1 (58cf8f9c35b355199727627d07ae34a4e2846d67),
x86_64-pc-windows-msvc, LLVM 23.1.1. From repository root:

    rustc --edition=2021 --crate-type cdylib -C opt-level=3 -C panic=abort -C strip=debuginfo -C link-arg=/Brepro -C link-arg=/DEBUG:NONE native/listing/listing.rs -o native/listing/af_listing.dll
    (Get-FileHash native/listing/af_listing.dll -Algorithm SHA256).Hash.ToLowerInvariant() | Set-Content native/listing/af_listing.sha256 -Encoding ascii
    python -m pytest -q tests/test_native_listing_optin.py

The checksum detects accidental mismatch or corruption, not authenticity
from an untrusted source. Like the file-vector kernel, this separate DLL is
not included in the existing PyInstaller manifest. R&D launcher
AutoFind-RND-Listing.cmd enables it for the ordinary isolated R&D profile.
Close other R&D launchers sharing the same home/port first.
