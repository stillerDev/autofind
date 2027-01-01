"""Worker-side extraction, OCR, chunking and embedding preparation."""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Iterable
from typing import Any

import numpy as np

from . import filevec, lifespan
from .chunker import chunk_spans, normalize
from .config import IndexConfig
from .embed.hashing import HashingEmbedder
from .embed.static import StaticEmbedder
from .extract import PLAIN_KINDS, extract_text
from .extract.dates import find_doc_date
from .extract.plain import extract_plain_bytes
from .group import dhash
from .images import load_image, thumbnail_bytes, visual_features
from .index_content import chunk_text
from .index_image_dedupe import find_twin_image as _worker_twin_image
from .index_image_dedupe import same_pixels as _same_pixels
from .index_native import native_read_hints as _native_read_hints
from .index_native import native_reader as _native_reader
from .index_results import FileResult
from .index_workers import worker_embedder as _worker_embedder
from .index_workers import worker_visual as _worker_visual
from .ocr import OcrUnavailable, ocr_image, ocr_page
from .scanner import sha256_file
from .store import _pack_text
from .symbols import extract_for


def _extract_batch_job(jobs, config: IndexConfig) -> list[FileResult]:
    """Worker side of a batch of light files: one pickle round-trip instead of
    one per file. Returns results in the same order as the jobs it received,
    so the main process can zip them back with their positions."""
    results = []
    prepared_cache: dict[bytes, dict] = {}
    for _, entry in jobs:
        try:
            payload = (
                _extract_image_job(entry, config)
                if entry.kind == "image"
                else _extract_text_job(entry, config, prepared_cache=prepared_cache)
            )
            if (os.environ.get("AUTOFIND_PACKED_TEXT_IPC", "0") == "1"
                    and entry.kind != "image"):
                # The worker already compressed this exact normalized text
                # for Store. For sufficiently large, compressible documents,
                # avoid a second copy in every completed future and its IPC
                # message. The parent restores just the document it persists.
                text = payload.get("text")
                packed = payload.get("packed")
                if (isinstance(text, str) and len(text) >= 32768
                        and isinstance(packed, tuple) and len(packed) == 5
                        and packed[1] == len(text)
                        and len(packed[3]) + len(packed[4]) < len(text) // 2):
                    payload = dict(payload)
                    del payload["text"]
                    payload["ipc_packed_text"] = True
                    del text
            if os.environ.get("AUTOFIND_PACKED_VECTOR_IPC") == "1" and entry.kind != "image":
                vector = payload.get("vector")
                if isinstance(vector, bytes) and vector and len(vector) % 4 == 0:
                    # Persistence stores exactly these sign bits, not the float
                    # magnitudes. Convert in the worker and avoid the raw 32x
                    # larger vector in the process-pool result.
                    array = np.frombuffer(vector, dtype=np.float32)
                    payload = dict(payload)
                    del payload["vector"]
                    payload["vector_bits"] = (int(array.size), filevec.to_bits(array))
            results.append(FileResult.from_payload(entry.kind, payload))
        except Exception as exc:
            # One unreadable file must not discard the other prepared results
            # from a multi-file extraction batch.
            results.append(FileResult.failed(f"{type(exc).__name__}: {exc}"))
    return results



def _extract_text_job(entry, config: IndexConfig, *, embedder=None, allow_reuse=True,
                      prepared_cache: dict[bytes, dict] | None = None) -> dict:
    """Worker side of a document: read, extract, chunk, embed. Everything that
    costs seconds happens here; the main process only writes.

    Plain text and code — the bulk of any corpus — are read ONCE: the digest
    and the text both come out of the same bytes. A file used to pay two
    open/read round-trips (one for the hash, one for extraction), which at
    small file sizes is nearly all the per-file cost."""
    timing: dict[str, float] = {}
    mark = time.perf_counter()
    # A previous digest is only an advisory skip: the parent validates it
    # again under its write transaction before using a metadata-only result.
    known_digest = getattr(entry, "indexed_digest", None) if allow_reuse else None
    if entry.kind == "other":
        # Name-only entry: no read, no hash, no chunks. The filename is the
        # searchable surface, which is all a binary or unknown format offers.
        return {"status": "name-only", "digest": "", "timing": timing}
    skip_content = bool(config.content_skip_over_mb and entry.size > config.content_skip_over_mb * 1024 * 1024)
    plain = entry.kind in PLAIN_KINDS and not str(entry.path).lower().endswith((".csv", ".tsv"))
    if plain:
        # csv/tsv are "text" to the store, but they read better row-shaped,
        # so they go through extract_text (see core/extract/__init__.py).
        cap = config.max_file_bytes
        native_read = _native_reader()
        if native_read is not None:
            # One C call: wide-path CRT read, SHA-256 and the same encoding
            # ladder as extract_plain_bytes, without Python reader/encoder
            # object churn.
            expected = known_digest if isinstance(known_digest, bytes) and len(known_digest) == 32 else None
            if (expected is not None or skip_content) and _native_read_hints():
                text, digest = native_read(entry.path, cap, expected, skip_content)
            else:
                text, digest = native_read(entry.path, cap)
            text = text or ""
        else:
            with open(entry.path, "rb") as handle:
                # Size is only a buffer-sizing hint: never trust it as EOF.
                # Probe past the scanned size, and grow to 1 MiB and then the
                # configured cap if the file changed during the scan.
                first = min(cap, max(4096, min(entry.size + 1, 1 << 20)))
                data = handle.read(first)
                medium = min(cap, 1 << 20)
                if len(data) == first and first < medium:
                    data += handle.read(medium - len(data))
                if len(data) == medium and cap > medium:
                    data += handle.read(cap - len(data))
            digest = hashlib.sha256(data).digest()  # covers the indexed prefix
            text = "" if skip_content or (known_digest and digest == known_digest) else extract_plain_bytes(data)
            del data  # digest and decoded text no longer need the raw input buffer
        timing["read"] = time.perf_counter() - mark
        mark = time.perf_counter()
    else:
        if entry.kind in PLAIN_KINDS and str(entry.path).lower().endswith((".csv", ".tsv")):
            from .extract.delimited import extract_delimited_with_digest

            if skip_content:
                # The CSV digest still covers the full file, not just its
                # sampled prefix. Name-only indexing needs no parser buffer.
                digest, text = sha256_file(entry.path), ""
            else:
                expected = known_digest if isinstance(known_digest, bytes) else None
                digest, text = extract_delimited_with_digest(
                    entry.path, config.max_file_bytes, expected_digest=expected,
                )
            timing["sha_extract"] = time.perf_counter() - mark
        else:
            digest = sha256_file(entry.path)
            timing["sha"] = time.perf_counter() - mark
            if known_digest and digest == known_digest:
                return {"digest": digest, "status": "same-content", "timing": timing}
            if skip_content:
                # The policy already discards extracted content below. Keep
                # the complete digest, but never start an Office/PDF/archive
                # parser or PDF OCR for a name-only entry.
                text = ""
            else:
                mark = time.perf_counter()
                text = extract_text(entry.path, entry.kind, config.max_file_bytes, ocr=config.ocr_enabled)
                timing["extract"] = time.perf_counter() - mark
    if known_digest and digest == known_digest:
        return {"digest": digest, "status": "same-content", "timing": timing}
    # content_skip_over_mb keeps the file's name and digest searchable but
    # omits its full text — the whole point of the `autofind config` setting.
    if skip_content:
        text = ""
    if not text or text.isspace():
        return {"digest": digest, "status": "no-text", "timing": timing}
    encoder = embedder if embedder is not None else _worker_embedder()
    # A worker batch owns its short-lived cache; paths, symbols, parser and
    # model-dependent output are never reused. Each file was independently
    # read/hashed and passes the normal content-skip/metadata policy above.
    # Only small text results already held by this batch are eligible, so the
    # packed IPC optimization does not keep a second uncompressed copy alive.
    cacheable = (prepared_cache is not None and plain and entry.kind in ("text", "code")
                 and type(encoder) is HashingEmbedder and len(text) < 32768)
    # Separate code keys from the existing plain-text cache. Each code path
    # still extracts its own language-dependent symbols from its own text.
    cache_key = digest
    if cacheable and entry.kind == "code":
        if isinstance(digest, bytes) and len(digest) == 32:
            cache_key = b"\x01" + digest
        else:
            cacheable = False
    if cacheable and prepared_cache is not None:
        cached = prepared_cache.get(cache_key)
        if cached is not None:
            result = {**cached, "doc_date": find_doc_date(cached["text"]), "timing": timing}
            if entry.kind == "code":
                result["symbols"] = [s.as_tuple() for s in extract_for(entry.path, cached["text"])]
            return result
    mark = time.perf_counter()
    # chunk_spans() normalises internally; slice the same normalised copy so
    # CRLF/leading space cannot shift a span away from its text.
    passages: Iterable[str]
    # The built-in hashing encoder consumes one string at a time. Avoid a
    # second document-sized list of overlapping chunk strings for large files;
    # Static-e5 can also consume bounded batches directly from these spans.
    # Custom/ONNX encoders and small files keep their existing list input.
    large_hash = type(encoder) is HashingEmbedder and len(text) >= 65536
    # The measured win is on multilingual documents, where each retained
    # passage can use two or four bytes per character. The ASCII book control
    # was dominated by extraction and kept the established path instead.
    large_static = (type(encoder) is StaticEmbedder and len(text) >= 1024 * 1024
                    and not text.isascii())
    if large_hash or large_static:
        norm = normalize(text)
        del text  # do not retain the pre-normalized CRLF/Unicode document
        spans = chunk_spans(norm, config.chunk_chars, config.chunk_overlap)
        passages = (norm[start:end] for start, end in spans)
    else:
        content = chunk_text(text, config.chunk_chars, config.chunk_overlap)
        del text
        norm, spans, passages = content.text, content.spans, content.chunks
    timing["chunk"] = time.perf_counter() - mark
    mark = time.perf_counter()
    if large_hash:
        vectors = encoder.encode_passages(passages, deduplicate=True)
    elif large_static:
        vectors = encoder.encode_passage_spans(norm, spans)
    else:
        vectors = encoder.encode_passages(passages)
    timing["embed"] = time.perf_counter() - mark
    mark = time.perf_counter()
    # Compressing the text and hashing it is CPU work the worker can do while
    # the main process is still writing an earlier file. Only the compressed
    # blocks cross the pipe, too, so the transfer shrinks.
    packed = _pack_text(norm)
    timing["pack"] = time.perf_counter() - mark
    # A single deterministic hashing passage is already the pooled vector.
    # Its encoder produces finite float32 values and canonical positive zero;
    # keep the general NumPy mean for custom embedders and multiple passages.
    if (type(encoder) is HashingEmbedder and vectors is not None
            and vectors.ndim == 2 and vectors.shape[0] == 1):
        vector_bytes = vectors[0].tobytes()
    else:
        vector_bytes = (
            filevec.mean_pool(vectors).astype(np.float32).tobytes() if vectors is not None else None
        )
    prepared: dict[str, Any] = {
        "digest": digest,
        # The document text travels once and the spans point into it, instead
        # of shipping a list of overlapping chunk strings that the writer then
        # has to store a second time.
        "text": norm,
        "spans": spans,
        "vector": vector_bytes,
        "packed": packed,
        "doc_date": find_doc_date(norm),
        "timing": timing,
    }
    if cacheable and prepared_cache is not None:
        if len(prepared_cache) >= 16 and entry.kind == "text":
            # Keep all prior text-cache admission opportunities. Code entries
            # may use spare slots, but never displace a plain-text result.
            code_key = next((key for key in prepared_cache if len(key) == 33 and key[:1] == b"\x01"), None)
            if code_key is not None:
                del prepared_cache[code_key]
        if len(prepared_cache) < 16:
            prepared_cache[cache_key] = dict(prepared) if entry.kind == "code" else prepared
    if entry.kind == "code":
        prepared["symbols"] = [s.as_tuple() for s in extract_for(entry.path, norm)]
    return prepared


def _extract_image_job(entry, config: IndexConfig) -> dict:
    """Worker side of a screenshot: decode, OCR, thumbnail, hash, embed."""
    timing: dict[str, float] = {}
    digest = None
    early_twin = None
    hinted = getattr(entry, "indexed_digest", None)
    if isinstance(hinted, bytes) and len(hinted) == 32:
        mark = time.perf_counter()
        digest = sha256_file(entry.path)
        timing["sha"] = time.perf_counter() - mark
        if digest == hinted:
            mark = time.perf_counter()
            early_twin = _worker_twin_image(config.db_path, digest, 0, exact_only=True)
            timing["twin"] = time.perf_counter() - mark
            # Only the actual image row at this path qualifies, not a
            # name-only duplicate. The writer validates its digest and image
            # payload again under the write lock before refreshing metadata.
            if early_twin == entry.path:
                return {"status": "same-content", "digest": digest, "timing": timing}
    mark = time.perf_counter()
    image = load_image(entry.path)
    if image is None:
        return {"status": "undecodable", "digest": digest if digest is not None else sha256_file(entry.path)}
    timing["decode"] = time.perf_counter() - mark
    if digest is None:
        mark = time.perf_counter()
        digest = sha256_file(entry.path)
        timing["sha"] = time.perf_counter() - mark
    phash = dhash(image)

    # Same bytes or same exact pixels already indexed? OCR costs a real
    # inference per copy, and a re-saved screenshot decodes to identical
    # pixels — one lookup covers the whole family. A phash match alone is
    # not proof (near-duplicate screenshots share the gradient hash while
    # differing by a line of text), so the decoded frames are compared
    # before any OCR is skipped.
    mark = time.perf_counter()
    # The worker config is the argument passed into this job; _WORKER_CONFIG is
    # only initialised inside worker processes, so reading it here gave the
    # main process (sequential/retry path) a None db_path and always "no twin".
    twin_match = ((early_twin, True) if early_twin is not None else
                  _worker_twin_image(config.db_path, digest, phash, include_exact=True))
    timing["twin"] = timing.get("twin", 0.0) + time.perf_counter() - mark
    if twin_match is not None:
        twin, exact_match = twin_match
        if twin == entry.path:
            # Exact self matches already carry digest evidence from the first
            # snapshot. Keep the existing recheck for a perceptual-only match;
            # the parent still verifies current digest/payload before reuse.
            exact = twin if exact_match else _worker_twin_image(config.db_path, digest, phash, exact_only=True)
            if exact == entry.path:
                return {"status": "same-content", "digest": digest, "phash": phash, "timing": timing}
        else:
            if exact_match:
                # Identical current bytes imply identical decoded pixels.
                # Rehash the candidate independently and verify its indexed
                # identity; only then avoid reopening and decoding both images.
                try:
                    twin_digest = sha256_file(twin)
                    if twin_digest == digest and _worker_twin_image(
                            config.db_path, twin_digest, phash, exact_only=True) == twin:
                        return {"status": "seen-image", "digest": digest, "phash": phash, "timing": timing}
                except OSError:
                    pass
            if _same_pixels(entry.path, twin):
                # Prove the candidate actually still represents indexed bytes.
                # Otherwise its old thumbnail/OCR may be stale despite its current
                # pixels matching this file.
                try:
                    twin_digest = sha256_file(twin)
                    exact = _worker_twin_image(config.db_path, twin_digest, phash, exact_only=True)
                except OSError:
                    exact = None
                if exact == twin:
                    return {"status": "seen-image", "digest": digest, "phash": phash, "timing": timing}

    ocr_text = ""
    engine_name = None
    # Bound before the try: OcrUnavailable must not leave the dict-building
    # code below reading an unassigned name.
    ocr_boxes = None
    # A laptop on battery skips the OCR pass: minutes of CPU per
    # screenshot is not worth a drained battery. The name and the
    # visual vector still index; text comes with the next plugged run.
    if config.ocr_enabled and not lifespan.on_battery():
        mark = time.perf_counter()
        try:
            if os.environ.get("AUTOFIND_REUSE_OCR_IMAGE", "0") == "1":
                # Image hashing, visual features and thumbnail already use
                # this decoded frame. OCR's existing page entry preprocesses
                # into independent pixels; avoid a second full file decode.
                result = ocr_page(
                    image, config.ocr_languages, config.ocr_engine,
                    cjk=config.ocr_cjk,
                    cjk_model=config.ocr_cjk_model,
                    cjk_keys=config.ocr_cjk_keys,
                )
            else:
                result = ocr_image(
                    entry.path, config.ocr_languages, config.ocr_engine,
                    cjk=config.ocr_cjk,
                    cjk_model=config.ocr_cjk_model,
                    cjk_keys=config.ocr_cjk_keys,
                )
            ocr_text = result.text
            engine_name = result.engine
            import json as _json
            ocr_boxes = _json.dumps(result.boxes, ensure_ascii=False) if result.boxes else None
        except OcrUnavailable:
            ocr_text = ""
        timing["ocr"] = time.perf_counter() - mark

    mark = time.perf_counter()
    content = chunk_text(ocr_text, config.chunk_chars, config.chunk_overlap)
    norm, spans, chunks = content.text, content.spans, content.chunks
    vectors = _worker_embedder().encode_passages(chunks) if chunks else None
    timing["embed"] = time.perf_counter() - mark
    mark = time.perf_counter()
    visual = _worker_visual()
    vector = visual.encode_image(image) if visual is not None else visual_features(image)
    timing["visual"] = time.perf_counter() - mark
    return {
        "digest": digest,
        "text": norm,
        "spans": spans,
        "vector": (
            filevec.mean_pool(vectors).astype(np.float32).tobytes() if vectors is not None else None
        ),
        "ocr_text": ocr_text,
        "ocr_boxes": ocr_boxes if config.ocr_enabled else None,
        "engine": engine_name,
        "width": image.size[0],
        "height": image.size[1],
        "thumb": thumbnail_bytes(image, config.thumb_size),
        "phash": phash,
        "visual": np.asarray(vector, dtype=np.float32).tobytes() if vector is not None else None,
        "doc_date": find_doc_date(norm),
        "timing": timing,
    }
