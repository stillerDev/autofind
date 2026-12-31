# Image digest hint for touches (experimental)

Enable `AUTOFIND_IMAGE_DIGEST_HINT=1` before indexing to skip image decoding in
ordinary process-worker extraction when the scanner already knows a persisted
32-byte digest. Default is off. No database migration or reindex is needed.

The worker always hashes current file bytes. A match with its advisory digest
also needs an exact image row at the same path; the writer checks the current
row and its image payload again under its transaction before updating stamps.
Name-only duplicates still follow the existing duplicate verification. A changed
hash still decodes the image and rebuilds its payload. The force and sequential
image paths are unchanged. Existing metadata snapshot guards and retry behavior
are retained.

This intentionally keeps an already-valid payload on a byte-identical touch,
without probing for a newly unavailable or transiently failing image decoder.
Use the default behavior if such decoder revalidation on every touch is needed.

On an isolated 48-image 768x768 PNG workload with two Windows processes, touch
indexing was 0.64 -> 0.45 s; fresh and changed-image controls were effectively
flat. All persisted image digests, thumbnails, visual vectors and metadata
matched. Do not infer the same improvement for a new index or small images.
