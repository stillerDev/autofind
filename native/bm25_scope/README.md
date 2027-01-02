# Optional exact native narrow-scope BM25 helpers (ABI 1)
Opt-in AUTOFIND_NATIVE_BM25_SCOPE=1 for Windows x64 source checkouts.
Default off. See [measurements and parity](../../docs/decisions/native-bm25-scope.md).
No new vocabulary or postings layout; no full score buffers.
Rust maps chunk IDs in existing row order and intersects validated posting
lists against <=512 rows. The Python scorer retains its global arithmetic,
prefix cap, token order, compound rules and scoped tie sorting. The native
library contains no score approximation and no model inference.

Build with Windows MSVC Rust toolchain, no dependencies:
```powershell
rustc --edition=2021 --crate-type cdylib -C opt-level=3 -C panic=abort -C strip=debuginfo -C link-arg=/Brepro -C link-arg=/DEBUG:NONE native/bm25_scope/scope.rs -o native/bm25_scope/af_bm25_scope.dll
[IO.File]::WriteAllText((Join-Path (Get-Location) 'native/bm25_scope/af_bm25_scope.sha256'),(Get-FileHash native/bm25_scope/af_bm25_scope.dll).Hash.ToLowerInvariant() + "`n")
```
