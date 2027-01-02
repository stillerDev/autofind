# Native fuzzy prototype (ABI 1)

Default OFF. Set `AUTOFIND_NATIVE_FUZZY=1` to enable the fuzzy subsequence tier on at least 256 existing candidates and the optional exact dense multi-token name/path nomination on indexes with at least 32,768 records (a bounded 1,024-match probe). It borrows the same flat NameIndex arrays and reuses the same bloom, non-ASCII cap and result limits. Unsupported Unicode or DLL/ABI/hash mismatch uses the original method. Only the byte-position nomination of dense literal tokens changes; original set ordering, scores, limits, SQLite, BM25, vector search, filters and storage remain unchanged. Single-token literal search stays on the existing path. The new ABI-1 export is optional, so older checked DLLs safely use the original regex.

From the project's root with the trusted Rust toolchain:

```powershell
rustc --edition=2021 --crate-type cdylib -C opt-level=3 -C panic=abort -C strip=debuginfo -C link-arg=/Brepro -C link-arg=/DEBUG:NONE native/fuzzy/fuzzy.rs -o native/fuzzy/af_fuzzy.dll
(Get-FileHash native/fuzzy/af_fuzzy.dll -Algorithm SHA256).Hash.ToLowerInvariant() | Set-Content native/fuzzy/af_fuzzy.sha256 -Encoding ascii
$env:AUTOFIND_NATIVE_FUZZY = '1'
python -m pytest -q tests/test_native_fuzzy_optin.py
```

Unset the environment variable to disable. The checksum guards accidental mismatch/corruption, not authenticity from an untrusted source; do not copy binaries/hashes from unknown third parties. This experiment targets Windows x64 only and is not included in the existing PyInstaller manifest.

The updated optional export was built with trusted local rustc 1.99.1 (58cf8f9c35b355199727627d07ae34a4e2846d67), x86_64-pc-windows-msvc, LLVM 23.1.1, using the deterministic release command above. Two consecutive builds produced identical SHA256; the ordinary MSVC debug directory otherwise embeds varying linker metadata. Verify the SHA256 file after rebuilding.

## Fused ASCII candidate filter (W128, optional ABI-1 export)

Enable `AUTOFIND_NATIVE_FUZZY=1` **and**
`AUTOFIND_FUSED_FUZZY_MASK=1`. The latter remains opt-in. The new export
borrows the existing signed int64 masks, name offsets/lengths and UTF-8
blob; fuses bloom inclusion and sorted literal exclusions with the
existing greedy scorer and stable heap. Only printable ASCII, contiguous
native-endian arrays, limit/skip at most 4096 and blobs below 2 GiB enter
the export. The first 256 survivors fit in a fixed stack array. If fewer
than 256 qualify, return just the small ordered nomination to the original
NumPy scorer. Thus the original native admission threshold, all
candidate positions, ranking, stable ties, skip and limit rules remain
unchanged. Non-ASCII/control characters retain the original HARD_CAP,
mtime-selection and Unicode scorer. Missing optional symbol/hash/ABI or
unsupported layouts fall back to the original implementation.

Real name sidecars concatenate variable-length text blobs and numeric
arrays without alignment padding. The previous native ABI-1 scorer
refused unaligned offsets/char counts and used NumPy on those indexes.
The new ASCII-only export uses bounded `read_unaligned` for mapped numbers
(no Rust slices/references into unaligned numeric arrays, no copies or
sidecar format changes). It validates each scored name's offsets, byte
length and terminator, and preserves the NumPy fallback's single-character
division formula where the old native scorer would refuse alignment.
The old ABI-1 functions retain the same signatures and behavior.

Two deterministic release builds of the updated DLL matched SHA256
`fc7a7b21e72949fc64f69868ab02d0a3a60e159f940bc69ca58b681b15f32fc6`.
52 Python tests passed (including real persisted unaligned mmap, forced
unaligned numeric views, stable equal-score ties, exact float scores,
literal removals, survivor threshold 255/256/257, Unicode cap and old DLL
fallback).

### Measured evidence (synthetic only)

`python tools/bench_fused_fuzzy_mask.py --rows 100000 --repeats 8 --order 0110`
creates 100,000 disposable metadata rows (no actual source files),
14.9 MB DB and 51.6 MB total fixture, then four fresh-process ABBA arms.
Existing masks/offsets were genuinely unaligned. Direct subsequence
measurements have 24 samples per arm; real loopback HTTP has eight per
query, unique cache keys and no history writes. Exact final payload
fingerprints match for all seven HTTP queries across four arms, plus
direct and aligned-control fingerprints. Eligible candidate HTTP calls
succeeded in all 16 timed requests/query; literal-only and nonASCII
controls correctly never invoke the fused export.

| Median (mapped index) | Old | Fused |
|---|---:|---:|
| Direct rpt, dense + 12 literal skips | 12.271 ms | 1.216 ms |
| HTTP rpt | 17.154 ms | 6.060 ms |
| Scoped HTTP rpt | 23.697 ms | 12.515 ms |
| Direct e, dense single byte | 6.626 ms | 1.000 ms |
| HTTP e | 10.500 ms | 4.410 ms |
| HTTP rare qqxz | 3.954 ms | 3.965 ms |
| HTTP literal-only abc | 5.350 ms | 5.392 ms |
| HTTP Unicode control | 56.730 ms | 56.401 ms |

The dense mapped case benefits most from eliminating the old alignment
fallback. Aligned (existing native) control, with explicit setup copies
outside the timings: rpt 1.739 -> 1.233 ms, single e 0.895 -> 0.942 ms.
Direct rare qqxz on mapped data was 0.264 -> 0.354 ms (slower by 0.09 ms);
the HTTP response remained neutral. No universal acceleration is claimed.

Direct traced temporary allocations: rpt 7,061,428 -> 4,652 bytes;
e 7,702,104 -> 4,397 bytes (NumPy fallback baseline). Aligned native
rpt 1,360,482 -> 4,556 and e 900,400 -> 4,349 bytes. Sampled actual process
RSS peaks during HTTP: rpt 89.06 -> 80.85 MiB, e 92.85 -> 80.85 MiB.
These values include the already mapped index and application HTTP
process, not the WebView shell. Sampling and allocator retention affect
the observed RSS; neither is a promise of a global application limit.
