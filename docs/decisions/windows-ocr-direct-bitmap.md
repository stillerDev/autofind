# Direct RGB input for Windows OCR

When `AUTOFIND_DIRECT_WINDOWS_OCR=1`, the built-in Windows recognizer accepts
ordinary decoded RGB pixels directly. Instead of encoding a lossless PNG and
then decoding it back into a Windows bitmap, fill the equivalent 96-DPI
straight-alpha BGRA8 bitmap in strips of up to 65,536 pixels. The alpha byte
is 255. No intermediate full-frame uncompressed byte string is kept.
The bitmap stays alive until recognition completes. The slow path remains
the default unless the launcher/user enables this setting.

Non-RGB inputs, image subclasses, *any* image metadata (including EXIF, ICC,
and transparency), unsupported WinRT projections or bitmap layouts retain
the prior path. Other OCR engines, selection, fallback, preprocessing and
cancellation/checkpoint behaviour are unchanged. Only bitmap construction
can fall back to PNG; a genuine recognizer error is not retried. The switch
neither changes the index format nor requires rebuilding an existing index.

## Reproduction on Windows

Run `python tools/bench_windows_ocr_input.py --order 01101001`; add
`--text-only` for the control without images. Every arm starts the same
background GUI indexing job in a new interpreter, opens a new temporary
profile, uses the normal progress callback and a cancellation probe, and
indexes the same generated files with two real spawned extractors. The
harness checks saved files/text/FTS, vectors, symbol and image evidence.
Peak memory is sampled from this job and its workers, not WebView2 or a
different running AutoFind instance.

On one Windows PC (Pillow 12.0.0, NP/WinRT and installed Windows OCR):
108 unique files comprising 8 pictures at 1280 × 720, 96 TXT/MD/PY/CSV and
4 PPTX. Four pictures have high-entropy backgrounds and four resemble
plain UI panels. ABBA + BAAB, four measurements per arm:

| Median | Encoded PNG | Direct bitmap |
| --- | ---: | ---: |
| Job start to finish | 0.995 s | 0.842 s |
| Indexer-reported duration | 0.925 s | 0.775 s |
| OCR time summed across workers | 0.750 s | 0.425 s |
| Sampled peak working set, process tree | 242.2 MiB | 225.7 MiB |

All eight arms indexed 108/108, produced all eight OCR payloads (2,230
characters), and matched on the saved content tested, including boxes,
thumbnails and both kinds of vectors. Eight independent controls without
images measured 0.502 vs 0.483 seconds with overlapping run times and
164.6 vs 164.4 MiB: there is no OCR optimization for a text-only tree.

The removed PNG payload was 54,878–56,985 bytes for the plain images and
1,665,964–1,670,326 bytes for the noisy ones. Both paths ultimately require
a 3,686,400-byte BGRA bitmap per image. The direct path fills that bitmap
in place and avoids both compression and the encoded stream. Pixel parity
tests compare every byte, DPI and pixel/alpha format against the actual
Windows PNG decoder for odd dimensions and multi-strip random images.
This is a first-run screenshot result, not a universal indexing or RAM limit.
