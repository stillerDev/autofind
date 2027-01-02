# Optional exact native reduction of Indra detector line components

Set `AUTOFIND_NATIVE_INDRA_LINES=1` on a Windows x64 checkout to opt in;
default off. This is a dependency-free, checksummed ABI-1 Rust DLL. The
existing pinned Indra ONNX model, OpenCV/Python 4-connected components,
Unicode model vocabularies, CTC recognition, script routing, line crop
geometry and reading order are **unchanged**.

Previously `decode_lines` materialized a full ownership mask and full-width
repeat/tile coordinate arrays, copied the owned labels and detector
planes, converted each weight to float64 in bincount and gathered
bounds for minimum/maximum reductions. The new kernel borrows the actual
float32 planes and int32 labels without copying. Its only scratch is
five eight-byte-per-component output columns (count, top/bottom sums,
left/right edges). It iterates the original C-order labels, computes
coordinate/weight arithmetic in float32 and adds each weight converted
to float64 in the original row-major order. Python still creates boxes
and removes lone-pixel noise with the exact existing math. No changed
threshold or approximation. Failure discards private scratch and runs the
existing NumPy method, including unsupported dtypes, dimensions,
non-contiguous/unaligned arrays, invalid labels, non-finite owned weights,
unavailable library, checksum/ABI mismatch and pages below 4,096 pixels.

## Stage measurement, real pinned model

`tools/bench_indra_native.py compare` generates synthetic English/Cyrillic/CJK
and English screenshots, verifies the existing pinned model files before
loading them, and compares actual Indra page recognition and detector lines.
An extra dense image uses the genuine detector graph at its maximum adaptive
input side of 2,048. Windows x64, NumPy 2.5.1, CPU ONNX on two threads;
both arms use bounded CJK batching and tiled grayscale. Twelve direct calls
per arm per map in ABBA order. After warm-up, compare full detector-line
decode wall time (including existing label step) and separate tracemalloc
peak during one decode (after allocating the model logits).

| Actual detector plane | Owned pixels / boxes | Median decode ms off → on | Traced peak bytes off → on |
|---|---:|---:|---:|
| mixed 352×512 | 18,968 / 20 | 1.661 → 0.628 | 2,031,432 → 1,081,728 |
| dense 384×512 | 29,228 / 38 | 1.437 → 0.624 | 2,318,536 → 1,180,032 |
| sparse 368×512 | 3,586 / 4 | 0.850 → 0.350 | 1,928,640 → 1,130,880 |
| dense at max side 768×1024 | 98,388 / 81 | 7.119 → 2.433 | 9,047,088 → 4,718,976 |

All 96 repeated complete line-box comparisons match their original boxes
bit-for-bit, including order; 48 successful native calls. Complete OCR
text and every detector-line box also matched on all three pages (830,
2,583 and 95 text characters respectively). Forced large logits were a
direct detector/decoder benchmark, not another complete page-read claim.
Tracemalloc observes Python/NumPy-hooked allocations, **not all OpenCV or
ONNX native memory**. The measured decoder-stage temporary memory drop
is approximately 41–49%, or 4.13 MiB on the large logits.

## Whole indexing entry point and process RAM

`tools/bench_indra_native.py index` uses two synthetic PNG screenshots in
isolated temporary homes and four fresh indexing subprocesses (ABBA;
normal `run_index`, single extraction worker, hashing text embedder,
explicit Indra preference, production Indra session configuration).
Only the existing model directory is read; no real user files are scanned.
Every arm indexes 2/2 screenshots with actual Indra, zero failures, and
identical text, thumbnails, file hashes, packed texts, chunk metadata,
file/image vectors, symbols and detector boxes. Compare the selected
persisted logical table contents excluding indexing wall timestamps.

| Metric (median) | Off | On |
|---|---:|---:|
| Peak process working set | 358.97 MiB | 358.74 MiB |
| Indexing wall time | 5.881 s | 5.804 s |

Off working-set samples: 376,545,280 and 376,270,848 bytes; on: 375,906,304
and 376,430,592 bytes. Off wall times: 5.863 and 5.899 s; on: 5.693 and 5.915 s.
Peak RSS includes model load; differences at this scale are effectively
flat. **No overall OCR/indexing speed or process-RAM reduction is claimed.**
The measured benefit is the detector-line reduction stage, not neural-network
inference and not a substitute for the separate bounded recognizer options.

Reproduce with a checked model directory and an explicit scratch home:

```powershell
$env:OPENBLAS_NUM_THREADS='2'
$env:OMP_NUM_THREADS='2'
$env:AUTOFIND_HOME="$PWD\\.qa-indra-test"
$env:AUTOFIND_INDRA_PACK_DIR='<verified model pack directory>'
python tools/bench_indra_native.py compare
python tools/bench_indra_native.py index
```

Unit regressions additionally compare all aggregate FP64 bits and output
component order with independent NumPy weights, varied magnitudes,
singleton noise, batching, unsupported inputs and absent/corrupt DLLs.
The full recognition/ordering logic remains the original Indra implementation.
