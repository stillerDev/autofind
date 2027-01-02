# Optional BM25 scoring kernel (ABI 1)
Experimental, not a new index. Opt-in via AUTOFIND_NATIVE_BM25_SCORE=1 on Windows x64.
The query parser, prefix range, IDF, token score reduction, scope, tie/ranking and
SQLite fallbacks remain unchanged. The kernel handles only large ordinary
unsealed InRamBM25 postings with supported numeric arrays and verified
arithmetic semantics. No memory of user text survives a call.

Build (Windows MSVC Rust toolchain, no dependencies):
```powershell
rustc --edition=2021 --crate-type cdylib -C opt-level=3 -C panic=abort -C strip=debuginfo -C link-arg=/Brepro -C link-arg=/DEBUG:NONE native/bm25/scoring.rs -o native/bm25/af_bm25.dll
[IO.File]::WriteAllText((Join-Path (Get-Location) 'native/bm25/af_bm25.sha256'),(Get-FileHash native/bm25/af_bm25.dll).Hash.ToLowerInvariant() + "`n")
```
