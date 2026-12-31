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
