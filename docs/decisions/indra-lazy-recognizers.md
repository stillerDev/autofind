# Optional lazy Indra recognizer graph initialization

`AUTOFIND_LAZY_INDRA_RECOGNIZERS=1` is manual and off by default. The
ordinary OCR chain, scripts, weights, crop/batch geometry, confidence
thresholds and output labels are unchanged.

Indra previously creates the base, CJK, RTL and world ONNX sessions
before processing the first page even if that page only uses one script.
The experiment opens detector, script classifier and orientation sessions
as before. The same canonical route/fallback plan initializes a base or
specialized recognizer only upon its first actual inference. The cached
shared session is reused thereafter; graph creation is serialized per
engine, inference still runs concurrently. There is no eviction, model
conversion or untested cross-script sharing.

## Compatibility and failure semantics

Only a pack for which all pinned file sizes and SHA-256s pass, including the
exact metadata bytes parsed by the engine, may defer initialization. A
custom/unverified/missing/corrupted pack retains the ordinary eager loader,
including an early failure in an unused recognizer. An ordinary Indra load
without this flag does not pay additional hashing.

The verified pack's deferred artifacts are checked again before and after
the path-based ORT constructor, including file identity/size/mtime
consistency across construction. Path-based loading avoids retaining the
complete model serialization inside Python ONNXRuntime. These checks detect
normal interrupted downloads/replacements; they do not constitute a
sandbox against an adversary swapping paths between system calls.

Runtime/provider-specific initialization errors that were previously
raised at eager construction can now be deferred until first use. A
deferred failure is sticky for the entire loaded engine instance, not a
successful empty line or a silently substituted recognizer. Subsequent
ordinary OCR calls fail through the existing outer fallback behavior.
A valid earlier page may already have completed before such a runtime
failure is detected; we do not claim that early failure timing is identical.
Nothing in the model pack or database is rewritten.

## Reproduction (Windows, pinned local pack)

```powershell
python tools/bench_indra_lazy_recognizers.py --pack PATH_TO_VERIFIED_INDRA_PACK
python -m pytest -q tests/test_indra_lazy_recognizers.py tests/test_ocr_indra.py tests/test_indra_cjk_subbatches.py
```

The benchmark uses synthetic Latin/Cyrillic, CJK, Hebrew RTL, Hindi/Thai and
mixed pages, identical profile flags and a new process per arm, no download
and no user index. It includes the public OCR image entry point with a fixed
Indra selection and the ordinary indexing pipeline (one worker). RSS/WS and
USS are sampled process-tree values, not a hard memory cap. A workload that
uses all groups eventually holds all sessions; any startup/first-script
saving need not persist through a fully multilingual corpus.

## Actual ABBA results on Windows x64

Python 3.13, installed ONNXRuntime CPU path (module version 1.32.0), pinned
Indra v1.1.0 pack, existing bounded CJK/grayscale/crop settings identical
in both arms. OMP/OpenBLAS/MKL set to two in both arms. These are medians
of two separate processes per mode, order 0,1,1,0.

| Public OCR image entry point | Eager | Lazy |
|---|---:|---:|
| First Latin/Cyrillic page: sessions created | 7 | 4 |
| First Latin/Cyrillic page: wall | 1.820 s | 1.549 s |
| First Latin/Cyrillic page: resident WS | 127.79 MiB | 102.13 MiB |
| First Latin/Cyrillic page: resident USS | 88.45 MiB | 62.85 MiB |
| First Latin/Cyrillic page: sampled peak WS | 146.21 MiB | 113.81 MiB |
| First Latin/Cyrillic page: sampled peak USS | 111.98 MiB | 79.25 MiB |
| Repeated Latin/Cyrillic page: resident WS | 131.20 MiB | 101.49 MiB |
| Repeated Latin/Cyrillic page: resident USS | 91.59 MiB | 62.30 MiB |
| Repeated Latin/Cyrillic page: sampled peak WS | 157.31 MiB | 132.24 MiB |
| Repeated Latin/Cyrillic page: sampled peak USS | 118.33 MiB | 93.32 MiB |
| Mixed page after all groups used: resident WS | 133.35 MiB | 135.10 MiB |
| Total wall for ten reads | 12.065 s | 12.206 s |
| Peak WS across all ten reads | 158.34 MiB | 158.99 MiB |

Lazy sessions were opened as needed: 4 after the Latin/Cyrillic page, 5
after the CJK page, 6 after RTL and 7 after world. The mixed page used
the now-cached groups. All 40 public OCR results, engine labels, line
ordering and actual internal per-line confidence readings matched
byte-for-byte in the canonical JSON fingerprint
`e88bfd829d75721d76e17496407fe964347b99c9565f8ad5d7b572b260fe07a9`.
The Latin cold-time saving should not be extrapolated to all scripts.

The real `run_index` interactive single-worker entry point was also
exercised on a one-image Latin/Cyrillic root and separately a five-image
multilingual root. Both arms used identical source files, preferred Indra,
fallback CJK disabled (fixed engine), and the real hashing embedder.

| Actual fresh indexing | Eager | Lazy |
|---|---:|---:|
| One image: wall | 1.802 s | 1.510 s |
| One image: resident WS | 138.54 MiB | 109.99 MiB |
| One image: resident USS | 97.39 MiB | 68.97 MiB |
| One image: peak WS | 157.09 MiB | 123.65 MiB |
| One image: peak USS | 121.02 MiB | 87.65 MiB |
| Five images: wall | 6.434 s | 6.397 s |
| Five images: peak WS | 167.79 MiB | 166.80 MiB |
| Five images: peak USS | 127.01 MiB | 126.46 MiB |

Each store had all 1/5 images indexed, zero failures or empty OCR and only
Indra labels. All 24 persisted image observations across these ABBA runs
matched, including OCR text/labels, thumbnails, file hashes, packed text,
chunk spans, and file vectors. One-image fingerprint:
`135ce9e45f536e958d550d6f104f592657d020434d7a5c2c38624ff6c292bcd8`.
Five-image fingerprint:
`4c102f15c12f74fabc152243379cdf841ee7c400d3fea42b9b2d2fe9e93b12f9`.

The one-image indexing peak drops ~21% WS/~28% USS; after all recognizers
have been needed, a memory or throughput advantage is not demonstrated in
the mixed corpus. Parallel multi-worker indexing, other model versions,
normal automatic OCR fallback choice quality and large CJK pages were
not separately benchmarked here. These are not measurements of the whole
visible WebView app.

Targeted tests: 63 passed, with concurrent once-only creation, legacy
unverified/eager corruption handling, rechecking files changed before or
during lazy loading, sticky runtime failure through the existing OCR
fallback path, and existing Indra/CLI/CJK/crop tests. Ruff and mypy clean.
