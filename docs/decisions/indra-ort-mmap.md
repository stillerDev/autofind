# Local qualified Indra ORT model mapping (opt-in)

The installed Windows x64 CPU ONNXRuntime 1.32.0 build supports ORT-format
model mapping. The experiment is based on the official Microsoft
[ORT mapping implementation](https://github.com/microsoft/onnxruntime/pull/28164):
the mapping-only option can remove a transient read buffer, while direct
initializers reference immutable mapped model bytes instead of duplicating
them in each process.

This is not a model change, quantization, a runtime/provider replacement,
or a claim that the full desktop app uses less than 100 MiB.

## Four-mode experiment

Converted the seven verified pinned Indra ONNX models into separate temporary
ORT files using the same installed runtime and CPU provider. Original pack
sizes and SHA-256s verified before and after the conversion. Conversion took
0.279 s and produced 27,094,624 bytes of ORT model files vs 26,612,259 source
ONNX bytes (metadata excluded; small additional local storage, not a smaller
model). The weights and derived models are never committed or bundled.

Independent one- and two-process arms used the same synthetic Latin/Cyrillic,
CJK, Hebrew, Hindi/Thai and mixed pages, public OCR image API, exact same CPU
configuration and flags, with lazy recognition and alternative deskew disabled.
Each arm had a cold eager graph initialization stage and six OCR requests per
process, including repeated mixed OCR. All graph input/output array hashes
(including exported raw logits/ids/confidence tensors), internal recognized line
confidence, final text and engine labels matched. There were 72 OCR requests
through 12 worker processes across these eight arms, all with the same
canonical SHA-256:

`52eca7f0bfbcf36956565b848df087ff9d298b68129b73816206edf4d923d959`

Memory is sampled whole worker process tree. Sum WS can double-count shared
mapped pages; USS is unique resident memory; Windows PrivateUsage is private
commit, not necessarily resident. Benchmark uses one arm per count/mode;
numbers demonstrate the mechanism/observed gain rather than highly precise
speed estimates.

| Mode, processes | Loaded WS / USS / private commit (MiB) | Inference peak WS / USS / private commit | After OCR WS / USS / private commit |
|---|---:|---:|---:|
| ONNX 1 | 113.05 / 80.72 / 117.39 | 158.48 / 121.45 / 188.83 | 127.74 / 88.80 / 158.22 |
| ORT ordinary 1 | 110.21 / 78.55 / 115.04 | 155.22 / 117.12 / 186.56 | 124.72 / 86.41 / 155.20 |
| ORT mmap-only 1 | 110.13 / 78.48 / 115.01 | 155.62 / 114.56 / 187.32 | 124.59 / 86.30 / 155.09 |
| ORT mmap + initializers 1 | 86.14 / 52.61 / 89.15 | 156.86 / 91.75 / 162.68 | 130.48 / 66.30 / 135.12 |
| ONNX 2 | 225.92 / 161.29 / 234.52 | 309.90 / 232.10 / 373.07 | 261.89 / 184.04 / 321.88 |
| ORT ordinary 2 | 220.48 / 157.16 / 230.18 | 329.13 / 249.52 / 394.35 | 254.11 / 177.49 / 315.16 |
| ORT mmap-only 2 | 220.43 / 157.12 / 230.23 | 308.05 / 227.99 / 370.98 | 256.07 / 179.47 / 317.43 |
| ORT mmap + initializers 2 | 172.60 / 105.54 / 178.70 | 307.75 / 181.24 / 319.68 | 257.67 / 129.31 / 267.20 |

Both direct-mode workers retained all seven actual .ort file mappings after
inference; mmap-only retained none. Direct mode saves about 28 MiB of
loaded private memory per worker and about 55 MiB aggregate private memory
for two workers. Sum working set under actual inference is almost flat.
Cold model initialization was 0.176 s ONNX vs 0.063 s direct (one process)
and ~0.26 vs ~0.07 s per process for two parallel loads; the subsequent
inference times were similar/noisy. This is not a general OCR speed claim.

## Guarded local loader

`AUTOFIND_INDRA_ORT_MMAP=1` plus an explicit separate
`AUTOFIND_INDRA_ORT_PACK_DIR` opts into the local cache. No model conversion
or download happens in the application. The cache's manifest, actual
artifact bytes and source pack must match the qualification in
`core/ocr/indra_ort.py`: exact tested artifact SHA-256s, pinned source files
(including metadata), exact runtime release/build, Windows x64 tested CPU
identity, four threads and the same CPU execution-provider/session options.
No unsupported host or invalid/missing artifact is used. It falls back to
the untouched ordinary ONNX loader. Conversion can produce nondeterministic
serialization bytes, even on the same host, so a newly converted pack is
not presumed equivalent.

The direct initializer mode needs immutable mapped contents. A Windows
file handle denies writes/deletes of each verified mapped model while its
session or any in-flight call exists. The ORT session owns the mapping,
and the path is checked for the exact expected bytes before and after
creation. A runtime exception switches that graph to its original ONNX
session once, logs the fallback and retries the same operation. The
qualification is a finite fixture, not a mathematical guarantee for
every possible future image or runtime change.

## Reproduction

```powershell
python tools/bench_indra_ort_mmap.py --pack PATH_TO_PINNED_INDRA_PACK
python tools/bench_indra_ort_mmap.py --pack PATH_TO_PINNED_INDRA_PACK --cache RETAINED_LOCAL_ORT_CACHE --counts 1 --modes onnx,direct --qualify
python tools/check_indra_ort_integration.py --pack PATH_TO_PINNED_INDRA_PACK --cache RETAINED_LOCAL_ORT_CACHE
```
The second command qualifies only an exact artifact set recognized by the
loader and requires a fresh raw-graph and public OCR comparison of those
actual files. No user index/profile is opened by these tools.

## Qualification of the retained artifacts and production-path verification

A second local conversion produced the same sizes and different file SHA-256s
for **all seven** ORT files. The strict loader initially rejected it and
correctly used ONNX. We did not relabel based on conversion success or assume
that the serialization is deterministic. The retained set was explicitly
requalified against a separate fresh ONNX baseline using all six OCR cases;
every raw input/output graph tensor, line score, final result and label again
matched the full fixture SHA. All seven files actually remained mapped. On this
second artifact set, loaded WS/USS/private commit measured
113.08/80.75/117.51 → 85.90/52.38/88.92 MiB, and inference peak USS
119.38 → 92.56 MiB. The loader pins those newly tested exact artifact hashes.

The qualified production loader was then tested through the actual
single-worker interactive `run_index` on a Latin/Cyrillic image and through
a separate public mixed-script OCR request, in three fresh-process arms:
ordinary ONNX, mapped eager, and mapped plus the existing verified lazy
recognizer option (all other flags identical). All persisted OCR labels,
text, thumbnail/hashes, packed content, chunks and file vectors matched,
along with actual raw graph/line-score hashes and mixed OCR output.

- Persisted index signature: `e73cbc08823b431b2a5ac160f651c5d185db82dbc827b4545a27a7521911045e`
- Latin index graph/line score signature: `34a686105c68fdc707b53528cc8706860d090d7aa790418f0e39997d21b38906`
- Mixed OCR signature: `9233d05a538dbcc4b778fe4974f998d35d0975f1ab11b83e2281b1d5b63d6b73`

Mapped eager held all seven file mappings. Mapped + lazy initially held just
detector, orientation, script and base recognizer (four), and after mixed
OCR it held seven. This is a separate **correctness** check of the
combined settings, not a new combined RAM or latency benchmark.

The explicit RAM profile may use the qualified cache if the retained
`.qa-indra-ort-w127/manifest.json` exists beside the launcher; ordinary
launchers do not enable it. The cache is local and ignored by Git; an arbitrary
re-conversion is not a substitute for these retained files. Each model
requires its exact tested local ORT hash, and unsupported systems, an absent
cache, or a mutated cache use ONNX instead. Copy only the already-qualified
manifest and seven tested artifacts; never overwrite a live mapped pack.

Targeted tests: 68 passed (15 new tests including all invalid manifest and
runtime fallback cases, real Windows deny-write/delete file guard, and shared
runtime fallback only once under concurrent calls), Ruff and mypy clean.
