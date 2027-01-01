# Optional native packed file-vector scorer (ABI 1)

Default OFF. Set `AUTOFIND_NATIVE_FILEVEC=1` to enable exact packed-vector lookup accumulation on at least 4,096 contiguous rows on Windows x64. The existing NumPy query lookup table, active column order, float32 additions, quantization, candidate limits, and top-k sorting remain unchanged. Missing/checksum/ABI mismatch, nonfinite lookup values, unsupported shape/layout, or smaller inputs use the established NumPy path. No new index or persistent vector cache is introduced.

Built using the trusted local Rust toolchain rustc 1.99.1 (58cf8f9c35b355199727627d07ae34a4e2846d67), x86_64-pc-windows-msvc, LLVM 23.1.1. Reproduce from the repository root:

```powershell
rustc --edition=2021 --crate-type cdylib -C opt-level=3 -C panic=abort -C strip=debuginfo -C link-arg=/Brepro -C link-arg=/DEBUG:NONE native/filevec/filevec.rs -o native/filevec/af_filevec.dll
(Get-FileHash native/filevec/af_filevec.dll -Algorithm SHA256).Hash.ToLowerInvariant() | Set-Content native/filevec/af_filevec.sha256 -Encoding ascii
$env:AUTOFIND_NATIVE_FILEVEC = '1'
python -m pytest -q tests/test_native_filevec_optin.py
```

Two consecutive builds produced identical SHA256. The checksum detects accidental mismatch or corruption, not authenticity from an untrusted source. Unset the variable to disable. The optional DLL is separate from the fuzzy and indexing native modules and is not included in the existing PyInstaller manifest.
For this R&D checkout, `AutoFind-RND-Filevec.cmd` enables the optional kernel and otherwise uses the standard R&D profile. Close the ordinary launcher first, because both share the same R&D home and port.
