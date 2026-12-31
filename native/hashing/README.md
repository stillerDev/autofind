# Native hashing-384 acceleration experiment (ABI 1)

Default OFF. Set `AUTOFIND_NATIVE_HASHING=1` to enable the exact native bucket accumulator for the existing default hashing-384 embedder. It does not change model identity, dimensions, tokenization, weighting, normalization or file-vector storage. Python retains Unicode `lower()` and `TOKEN_RE`; Rust counts the ordered features, calculates CRC32 and accumulates signed buckets; NumPy still normalizes the identical raw vectors. E5/static/CLIP remain unchanged.

The DLL loader validates SHA256 and ABI and selects NumPy's actual float-promotion rule. Its self-test compares raw float32 bytes with the original Python feature pipeline. Unsupported/missing/corrupt DLL or inputs return to the original implementation. The checksum detects mismatch/corruption, not authenticity from an untrusted source. Only load a DLL you built or trust.

From the project's root with the trusted Rust toolchain:

```powershell
rustc --edition=2021 --crate-type cdylib -C opt-level=3 -C panic=abort native/hashing/hashing.rs -o native/hashing/af_hashing.dll
(Get-FileHash native/hashing/af_hashing.dll -Algorithm SHA256).Hash.ToLowerInvariant() | Set-Content native/hashing/af_hashing.sha256 -Encoding ascii
$env:AUTOFIND_NATIVE_HASHING = '1'
python -m pytest -q tests/test_native_hashing_optin.py
```

Unset the environment variable to disable. The existing native fuzzy toggle is independent and can be on simultaneously. Windows x64 DLL; source runs are tested, frozen packaging is not included.
