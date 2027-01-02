# Page-local shared Windows OCR bitmap (experimental)

`AUTOFIND_SHARE_WINDOWS_OCR_BITMAP=1` plus `AUTOFIND_DIRECT_WINDOWS_OCR=1` lets multiple concrete Windows OCR language packs recognize the same prepared bitmap sequentially. There is no model, threshold, language ordering, preprocessing, fallback or database change. The bitmap is scoped to the primary pass and disposed before any other engine/fallback. If the direct conversion is unsupported, use the previous PNG path. After recognition fails, do not reuse the bitmap or retry the same recognition. No cross-page bitmap caching.

## Windows ru and en-US, 24 synthetic RGB pages

12 sparse/blank and 12 dense English/Russian images (1600×900 or 1920×1080). Four alternating measurements per mode after warm-up, actual Windows OCR primary tier, CJK fallback disabled for isolation. All 192 complete OCR results (text, engine, confidence, lines, boxes) matched. No files outside the fixture are read.

| Workload, median for 12 pages | Before | Shared |
|---|---:|---:|
| Sparse/blank pages using both language packs | 889.59 ms | 796.40 ms |
| Direct bitmap preparations, sparse pages | 24 | 12 |
| Dense pages accepted by first pack | 286.82 ms | 284.55 ms |
| Direct bitmap preparations, dense pages | 12 | 12 |

Sparse primary-tier latency fell 10.5%; an earlier replay gave 9.5%. Dense path is effectively unchanged. The full OCR pipeline including Indra or CJK fallback, application RAM, and first-index wall time were not benchmarked: do not claim those gains. No handwritten-text accuracy improvement is implied. 66 related OCR regression tests, Ruff and mypy passed.

Reproduce: `python tools/bench_shared_windows_ocr.py`; `python -m pytest -q tests/test_shared_windows_ocr_bitmap.py`.
