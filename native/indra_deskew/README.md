# Optional native Indra deskew score (ABI 1)

Set `AUTOFIND_NATIVE_INDRA_DESKEW=1` to replace only the 400/800 px
thumbnail row-sharpness evaluator in Indra OCR. The input must be a
contiguous uint8 ndarray, width and height in 1..800. Unsupported layout,
missing DLL, wrong checksum/ABI, other platform, NumPy other than 2.x,
failed one-time scalar-promotion/rounding calibration, or rejected argument
falls back to the original NumPy rotation-and-reduction. The optional
10,240-byte Windows x64 DLL has no model, NumPy, Python, or other
third-party native dependency. Model loading, orientation, full-page
rotation, detector, recognizer, language, confidence, fallback and
angular search order remain the existing Python/ONNX code.

The kernel borrows the immutable input, evaluates inverse affine coordinates
in the original float32 expression order using Python's sin/cos converted
to float32, samples four neighbors with out-of-image zero, applies
round-to-nearest-even before adding each uint8 pixel into its row sum, and
accumulates squared differences of adjacent integer rows. It retains two
row sums, a score, and scalar interpolation state; no full rotated image,
coordinate grids, or temporary sampling arrays. The maximum possible score
`799 * (255 * 800)^2 < 2^45` fits an exact IEEE-754 binary64 integer,
so NumPy's original float64 summation is exact as well. Rust does not use
fused multiply-add or fast-math, and exact ties are compared by the original
Python selector.

## Build and verification

Windows MSVC rustc 1.99.1 (58cf8f9c3), x86_64-pc-windows-msvc; two
consecutive builds produced identical SHA-256:

`3f15b384c8700cb6c1427df8190c7b8ac6072548d4d9834cd8caf4d03f0191b6`.

```powershell
rustc --edition=2021 --crate-type cdylib -C opt-level=3 -C panic=abort -C strip=debuginfo -C link-arg=/Brepro -C link-arg=/DEBUG:NONE native/indra_deskew/deskew.rs -o native/indra_deskew/af_indra_deskew.dll
(Get-FileHash native/indra_deskew/af_indra_deskew.dll -Algorithm SHA256).Hash.ToLowerInvariant() | Set-Content native/indra_deskew/af_indra_deskew.sha256 -Encoding ascii
rustc --edition=2021 --test -C opt-level=3 native/indra_deskew/deskew.rs -o "$env:TEMP/af-indra-deskew-test.exe"
& "$env:TEMP/af-indra-deskew-test.exe"
python -m pytest -q tests/test_native_indra_deskew.py tests/test_tiled_indra_rotate.py
```

Unit tests check random thumbnails (including odd and one-pixel sides),
angles including quarter turns and fractions, maximum integer bound,
half-even interpolation, exact tie ordering, actual full-grid deskew
and conservative fallback. DLL checksum detects accidental damage or
mismatch; it is not an authenticity certificate for untrusted binaries.

The model benchmark only reads an already-installed verified Indra pack
and constructs three artificial documents (two tilted EN/RU and one
quarter-turned EN). Each arm loads the same pinned models and selects the
same CPU provider/two threads, then calls the ordinary OCR chain with
`preferred="indra"` and CJK fallback explicitly off to isolate this engine
(no user OCR configuration is changed). Timings exclude loading sessions,
include preprocessing/orientation/detection/recognition, and measure this
isolated process, not the live application or its WebView. To reproduce:

```powershell
python tools/bench_indra_deskew.py --pack "$env:USERPROFILE/.autofind/ocr-indra" --order 0110
```

On one Windows PC (NumPy 2.5.1), ABBA fresh process order:

| Median for 3 pages | NumPy | Native |
|---|---:|---:|
| Full OCR chain | 8.230 s | 2.130 s |
| 298 row-score calls | 7.028 s | 0.609 s |
| Loaded-session starting RSS | 116.7 MiB | 116.8 MiB |
| Sampled peak RSS | 205.9 MiB | 207.1 MiB |

Wall time decreases 74.1% (3.86x), measured evaluator time decreases
91.3% (11.54x). All four runs exactly match 298 angle scores, measured
angles (-7.5, 12.0, 0.0, 0.0), quarter turns (0, 0, 1), all 15 detector
boxes, per-line recognition/confidence, and complete OCR text (530
characters). A separate 600x800 random-thumbnail check measured around
80–85ms NumPy and 4.3–5.5ms native per angle; traced working allocations
for a single score were 55,689,778 versus 640 bytes including the Python
wrapper. The kernel itself allocates no heap memory. End-to-end OCR
sampled RSS is effectively neutral; ONNX sessions and recognizers still
require memory. No change to model quality is claimed beyond the measured
exact parity. Results do not predict runtime for other OCR engines, file
types, or a full scan.
