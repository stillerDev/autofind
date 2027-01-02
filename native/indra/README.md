# Optional Indra detector-line reducer (ABI 1)
Set AUTOFIND_NATIVE_INDRA_LINES=1 to opt in on Windows x64; default is off.
See [parity and measurements](../../docs/decisions/native-indra-lines.md).
The kernel borrows the detector's contiguous float32 planes and existing
int32 connected-component labels. It does not change model inference,
segmentation, boxes' final arithmetic, CTC recognition or reading order.
No model weights are bundled.

Windows MSVC Rust toolchain, no dependencies:
```powershell
rustc --edition=2021 --crate-type cdylib -C opt-level=3 -C panic=abort -C strip=debuginfo -C link-arg=/Brepro -C link-arg=/DEBUG:NONE native/indra/lines.rs -o native/indra/af_indra.dll
[IO.File]::WriteAllText((Join-Path (Get-Location) 'native/indra/af_indra.sha256'),(Get-FileHash native/indra/af_indra.dll).Hash.ToLowerInvariant() + "`n")
```
