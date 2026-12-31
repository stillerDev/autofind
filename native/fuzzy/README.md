# Native fuzzy prototype (ABI 1)

Default OFF. Set `AUTOFIND_NATIVE_FUZZY=1` to enable only the fuzzy subsequence tier on at least 256 existing candidates. It borrows the same flat NameIndex arrays and reuses the same bloom, non-ASCII cap and result limits. Unsupported Unicode or DLL/ABI/hash mismatch uses the original method. SQLite, BM25, vector search, literal search, filters and storage remain unchanged.

From the project's root with the trusted Rust toolchain:

```powershell
rustc --edition=2021 --crate-type cdylib -C opt-level=3 -C panic=abort native/fuzzy/fuzzy.rs -o native/fuzzy/af_fuzzy.dll
(Get-FileHash native/fuzzy/af_fuzzy.dll -Algorithm SHA256).Hash.ToLowerInvariant() | Set-Content native/fuzzy/af_fuzzy.sha256 -Encoding ascii
$env:AUTOFIND_NATIVE_FUZZY = '1'
python -m pytest -q tests/test_native_fuzzy_optin.py
```

Unset the environment variable to disable. The checksum guards accidental mismatch/corruption, not authenticity from an untrusted source; do not copy binaries/hashes from unknown third parties. This experiment targets Windows x64 only and is not included in the existing PyInstaller manifest.
