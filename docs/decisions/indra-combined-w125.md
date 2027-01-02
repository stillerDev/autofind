# Combined OCR W125: two Rust kernels and lazy verified sessions

The three separate improvements can coexist. Both native modules are opted into by the local R&D launchers, lazy recognizers only in the experimental RAM profile (off in normal code and regular profile). The shared Windows OCR bitmap is independently enabled when the direct path exists. No model or OCR quality changes are claimed.

Fresh-process ABBA of three generated EN/RU tilted/quarter-turned pages (Windows, pinned Indra, CPU 2 threads), all three Indra options off/on. `tools/bench_indra_deskew.py --pack PATH --combined --order 0110` compares the complete OCR content, all 298 angle scores, angle/turn decisions, detector boxes and line confidence. All four arms are exact. Medians:

| Stage | Before | Combined |
|---|---:|---:|
| Pipeline model setup | 0.247 s | 0.142 s |
| Full OCR after setup | 8.072 s | 2.133 s |
| Session/current WS before recognition | 117.29 MiB | 85.73 MiB |
| Sampled peak process WS | 208.15 MiB | 179.37 MiB |
| 298 row-angle scores | 7.012 s | 0.590 s |

3.78x full OCR after setup and 13.8% lower measured peak process WS on this specific fixture. No claims about total Windows desktop memory, other OCR engines, mixed-script peak savings, or all-file first indexing. Model setup and OCR time are measured separately. See [deskew](../../native/indra_deskew/README.md), [line decoder](native-indra-lines.md), and [lazy sessions](indra-lazy-recognizers.md) for individual scopes and caveats. Independently compiled DLL hashes matched. Combined opt-in targeted suite: 81 tests passed.
