# Borrow decoded RGB for Windows OCR (opt-in)

## Context

The Windows OCR path consumes a PNG via WinRT. Even with the existing
`AUTOFIND_REUSE_OCR_IMAGE` and `AUTOFIND_BORROW_RGB_IMAGES` switches, a large
unchanged RGB frame was copied by preprocessing and again before PNG encoding.
These copies are unnecessary for the built-in Windows engine, which only reads
pixels. The generic preprocessing API must still return independent pixels for
custom engines that may mutate their input.

## Decision

`AUTOFIND_BORROW_WINDOWS_OCR_RGB=1` enables the shared-core, detached wrapper
only on pinned Pillow 12.0.0, base decoded RGB images of at least one million
pixels, without transparency or a file-backed mapping. The wrapper has its own
encoder state and info dictionary. The unchanged page path is specific to
exact `WindowsOcr`, RGB preprocessing, width at least `SMALL_TEXT_WIDTH` and
area at most `MAX_PIXELS`; actual resizing and every other engine retain the
existing preprocessing. The PNG encoder itself can borrow the RGB result of
preprocessing, including resized results. Other modes, Pillow builds and
image subclasses use the previous copy. Default remains off.

There is no persisted schema or OCR selection change. No reduced resolutions,
modified OCR confidence thresholds, privacy policy changes, or extra disk
sidecars. Exception handling and generic-engine independent pixel behavior
remain intact.

## Measurements

Windows desktop, Python 3.13, Pillow 12.0.0, Windows OCR `eng`, 2 generated
4000x2400 PNG/JPEG screenshots with 18 invoice text rows each, real
`run_index` one-worker ABBA (each arm two independent fresh indexes). Parent
process tree sampled every 25ms with psutil. Both arms have identical OCR,
thumbnail, stored text/chunks, binary vectors and image records (all compared
fields except per-run `indexed_at` timestamp), exact search hits/scores under
fixed recency clock. All runs indexed both files with zero failures.

| Profile | Peak tree WS (MiB) | Peak tree USS (MiB) | Index wall (s) |
| --- | ---: | ---: | ---: |
| ordinary | 282.15 -> 245.90 (-12.85%) | 254.84 -> 218.57 (-14.2%) | 1.28 -> 1.33 |
| existing RAM switches | 282.17 -> 245.57 (-13.0%) | 254.68 -> 218.15 (-14.3%) | 1.32 -> 1.30 |

Timing is neutral/noisy; the claim is a peak-memory reduction for this specific
large Windows OCR workload, not an overall performance gain for text indexing
or entire application. Small images, other engines and unsupported Pillow
versions are not expected to benefit. Direct tests cover encoded PNG bytes,
EXIF orientation, source lifetime, exception, independent custom engine
pixels, fallback modes/resize and actual Windows OCR text/boxes.

Two-worker supplemental test (real spawned workers, four 4000x2400 files,
preseeded file IDs) confirmed canonical per-path image/text/chunk/vector
fingerprints in all eight runs. The ordinary profile reduced tree peak WS
from 615.12 to 541.36 MiB (-12.0%) and USS 540.29 to 466.73 MiB (-13.6%).
The RAM profile already peaked near 541 MiB; no additional reduction was
established in that profile with two workers. Concurrent indexing may assign
chunk IDs in a different order, and broad tied-query ranks varied between two
baseline runs themselves despite equal canonical persisted contents. Therefore
this supplemental test does not establish exact broad ranking parity for
parallel fresh indexes; the one-worker ABBA above does.
