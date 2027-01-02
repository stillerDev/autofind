"""Parent-process persistence for worker-prepared index results."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date

import numpy as np

from .index_results import FileResult
from .index_stats import IndexStats
from .scanner import FileEntry
from .store import Store


class PreparedReuseInvalid(RuntimeError):
    """The digest-only worker result no longer has matching persisted content."""


@contextmanager
def atomic_file_write(store: Store, stats: IndexStats):
    """Restore persistence counters if later writes in that file fail."""
    counters = ("indexed", "skipped", "chunks", "images", "symbols", "duplicates", "ocr_empty")
    before = tuple(getattr(stats, name) for name in counters)
    try:
        with store.file_savepoint():
            yield
    except BaseException:
        for name, value in zip(counters, before, strict=True):
            setattr(stats, name, value)
        raise


def store_prepared(
    entry: FileEntry,
    prepared: dict | FileResult,
    store: Store,
    stats: IndexStats,
    allow_stale_rename: bool = True,
    *, force: bool = False, atomic: bool = True,
) -> str:
    """Persist one prepared payload.

    `atomic=False` is only for a caller that already owns a batch savepoint
    and restores the stats counters, new-path markers and SQLite state
    itself if any file in that batch fails.
    """
    if isinstance(prepared, FileResult) and prepared.outcome == "error":
        return _store_prepared(entry, prepared, store, stats, allow_stale_rename, force=force)
    if not atomic:
        try:
            return _store_prepared(entry, prepared, store, stats, allow_stale_rename, force=force)
        finally:
            store.end_new(entry.path)
    try:
        with atomic_file_write(store, stats):
            return _store_prepared(entry, prepared, store, stats, allow_stale_rename, force=force)
    finally:
        store.end_new(entry.path)


def _store_prepared(
    entry: FileEntry,
    prepared: dict | FileResult,
    store: Store,
    stats: IndexStats,
    allow_stale_rename: bool = True,
    *, force: bool = False,
) -> str:
    """Write one worker payload in the parent and return its progress status.

    The worker never receives the Store connection. The writer rechecks
    same-content and duplicate decisions against current database state.
    """
    if isinstance(prepared, FileResult):
        if prepared.outcome == "error":
            store.end_new(entry.path)
            stats.failed += 1
            stats.errors.append((entry.path, prepared.error or "file processing failed"))
            return "error"
        prepared = prepared.payload
    status = prepared.get("status", "index")
    # Consume the marker at the top: every early return below (name-only,
    # undecodable, duplicate, same-content) must leave the writer clean.
    fresh = store.is_new(entry.path)
    store.end_new(entry.path)
    if status == "name-only":
        store.record_name_only(entry.path, entry.size, entry.mtime, "", "other", expect_new=fresh)
        stats.indexed += 1
        return status
    if status == "undecodable":
        if prepared.get("digest") is not None:
            store.record_name_only(
                entry.path, entry.size, entry.mtime, prepared["digest"], entry.kind, expect_new=fresh,
            )
        stats.skipped += 1
        return status
    if status == "same-content":
        # The worker saw this exact path already indexed (touched, bytes
        # unchanged) and skipped the expensive image work. Refresh the row and
        # leave the rest of the payload absent — it has no width/height/text.
        if force:
            raise PreparedReuseInvalid("indexed digest changed since extraction was scheduled")
        digest = prepared["digest"]
        if entry.kind != "image" and isinstance(digest, bytes) and len(digest) == 32:
            if not store.refresh_nonimage_if_digest(entry.path, entry.size, entry.mtime, entry.kind, digest):
                raise PreparedReuseInvalid("indexed digest changed since extraction was scheduled")
        else:
            # Image reuse additionally proves that its payload and stamps
            # still match. Keep the existing legacy/image validation path.
            existing = store.get_file(entry.path)
            if (existing is None or existing["sha256"] != digest
                    or (entry.kind == "image" and not store.image_payload_available(entry.path))):
                raise PreparedReuseInvalid("indexed digest changed since extraction was scheduled")
            store.refresh_indexed_metadata(
                int(existing["id"]), entry.size, entry.mtime, entry.kind, digest,
            )
        stats.skipped += 1
        return "same-content"
    if status == "seen-image":
        # A pixel-identical copy of something already indexed: refresh this
        # path's file row, count the copy, and write nothing else — no OCR,
        # no chunks, no thumbnail. The twin carries the search.
        store.record_name_only(
            entry.path, entry.size, entry.mtime, prepared["digest"], entry.kind, expect_new=fresh,
        )
        stats.skipped += 1
        stats.duplicates += 1
        return "duplicate"
    digest = prepared["digest"]
    # Identical bytes at a new path with the old path gone are a rename, not a
    # copy. Reuse the row so notes/tags/pins stay attached to the file id.
    # The per-file savepoint already owns SQLite's write lock. When an
    # existing destination is verified here, a relocation cannot succeed:
    # it would overwrite that destination's ID. Avoid scanning every same-
    # digest copy on disk (quadratic when many files adopt identical bytes).
    existing = store.get_file(entry.path) if not fresh else None
    moved = store.relocate_stale(digest, entry.path) if allow_stale_rename and existing is None else None
    if not force and (moved is not None or not fresh):
        if moved is not None:
            existing = store.get_file(entry.path)
        if existing and existing["sha256"] == digest and (
            entry.kind != "image" or store.image_payload_available(entry.path)
        ):
            store.refresh_indexed_metadata(int(existing["id"]), entry.size, entry.mtime, entry.kind, digest)
            stats.skipped += 1
            return "same-content"
    if status == "no-text":
        store.record_name_only(entry.path, entry.size, entry.mtime, digest, entry.kind, expect_new=fresh and moved is None)
        stats.skipped += 1
        return status
    if not force and entry.kind == "image" and store.has_live_image_twin(digest, entry.path):
        store.record_name_only(entry.path, entry.size, entry.mtime, digest, entry.kind, expect_new=fresh and moved is None)
        stats.duplicates += 1
        stats.skipped += 1
        return "duplicate"
    if prepared.get("ipc_packed_text"):
        from .store_text_codec import unpack_worker_text

        chunks = unpack_worker_text(prepared["packed"])
    else:
        chunks = prepared.get("text") or ""
    spans = prepared.get("spans") or []
    vector = (
        np.frombuffer(prepared["vector"], dtype=np.float32)
        if prepared.get("vector") is not None
        else None
    )
    packed = prepared.get("packed")
    # For newly inserted rows only, write the known packed digest and date
    # receipt with the initial metadata. A stale scan hint falls back to
    # full replacement, including the reference update.
    reference = None
    if fresh and moved is None and packed is not None and chunks and spans:
        no_date = "doc_date" in prepared and prepared["doc_date"] is None
        reference = (packed[0], date.today().year if no_date else 0, packed[0] if no_date else None)
    file_id, actually_fresh = store.upsert_prepared_file(
        entry.path, entry.size, entry.mtime, digest, entry.kind,
        doc_date=prepared.get("doc_date"), expect_new=fresh and moved is None, prepared_reference=reference,
    )
    # A missing key means the producer did not evaluate a date. An explicit
    # None is a successful negative probe; persist it with the content hash
    # in the content reference, so finalization need not read it again.
    prepared_kwargs = {"doc_date": prepared["doc_date"]} if "doc_date" in prepared else {}
    if "vector_bits" in prepared:
        prepared_kwargs["prepared_vector_bits"] = prepared["vector_bits"]
    stats.chunks += store.replace_chunks(
        file_id, chunks, spans, vector, packed, fresh=actually_fresh,
        reference_prepared=actually_fresh and reference is not None,
        retain_identical_text=not force and entry.kind == "text",
        retain_verified_blob=not force and entry.kind not in ("text", "image"),
        **prepared_kwargs,
    )
    if not actually_fresh and "doc_date" not in prepared:
        store.set_doc_date(file_id, None)
    symbols = prepared.get("symbols") or []
    if entry.kind == "code" and (symbols or not actually_fresh):
        stats.symbols += store.replace_symbols(file_id, symbols)
    if entry.kind == "image":
        visual_vector = (
            np.frombuffer(prepared["visual"], dtype=np.float32)
            if prepared.get("visual") is not None
            else None
        )
        store.upsert_image(
            entry.path, file_id, digest, prepared["width"], prepared["height"],
            entry.size, entry.mtime, prepared.get("thumb"),
            prepared.get("ocr_text") or None, prepared.get("engine"),
            vector=visual_vector, phash=prepared.get("phash") or 0,
            ocr_boxes=prepared.get("ocr_boxes"),
        )
        stats.images += 1
        status = "index-image"
        if not (prepared.get("ocr_text") or "").strip():
            stats.ocr_empty += 1
    stats.indexed += 1
    return status
