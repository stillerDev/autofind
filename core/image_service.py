"""Image retrieval scenarios shared by the local HTTP interface."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import threading
from pathlib import Path

from . import vault as vault_mod
from .privacy import is_sensitive

# Lazy, ephemeral previews: never OCR/extract containers or retain a raw-file
# cache. Bound both compressed bytes and decoded pixel count, including parallel
# hover requests. Existing indexed JPEG thumbnails avoid these costs entirely.
RAW_IMAGE_BYTES = 12 * 1024 * 1024
RAW_IMAGE_PIXELS = 8_000_000
RAW_TEXT_BYTES = 256 * 1024
INDEX_TEXT_CHARS = 2_000_000
INDEX_TEXT_BYTES = 10 * 1024 * 1024
PREVIEW_EDGE = 960
_PREVIEW_BORROW_MIN_PIXELS = 1_000_000
_RAW_SLOTS = threading.BoundedSemaphore(2)


def _blocked(path, config) -> bool:
    if config is None:
        return is_sensitive(path)
    return bool(config.privacy and not config.allow_sensitive and
                is_sensitive(path, config.privacy_categories))


def _sealed(store) -> bool:
    # Read persisted mode, never interpret a failed metadata query as permission
    # to read the original document outside its vault.
    try:
        return store.get_meta("sealed") not in (None, "0")
    except Exception:
        return True


def _same_generation(store, row) -> bool:
    current = store.file_by_id(int(row["id"]))
    return current is not None and all(
        current[key] == row[key] for key in ("path", "sha256", "size", "mtime", "kind")
    )


def _verified_raw(store, row, config, byte_limit: int) -> bytes | None:
    """Only a local regular file at the indexed path with exact indexed bytes."""
    if _sealed(store) or _blocked(row["path"], config):
        return None
    path = Path(row["path"])
    try:
        # Avoid network/device paths, symlink/junction redirection and stale IDs.
        if not path.is_absolute() or (os.name == "nt" and path.drive.startswith("\\\\")):
            return None
        resolved = path.resolve(strict=True)
        if resolved != path.absolute() or _blocked(resolved, config):
            return None
        stamp = path.stat()
        size = int(row["size"])
        if config is not None:
            byte_limit = min(byte_limit, int(config.max_file_bytes))
        if not stat.S_ISREG(stamp.st_mode) or not 0 < size <= byte_limit:
            return None
        if stamp.st_size != size or abs(stamp.st_mtime - row["mtime"]) >= 1e-6:
            return None
        digest = row["sha256"]
        if not isinstance(digest, bytes) or len(digest) != 32:
            return None
        with path.open("rb") as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(stamp, opened):
                return None
            data = handle.read(byte_limit + 1)
        if len(data) != size or hashlib.sha256(data).digest() != digest:
            return None
        # A concurrent index replacement/seal/privacy change cannot authorize
        # the previous file generation. No raw bytes survive the request.
        if not _same_generation(store, row):
            return None
        if _sealed(store) or _blocked(path, config):
            return None
        return data
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return None


def _raw_image(store, row, config, edge: int) -> bytes | None:
    from PIL import Image, ImageOps

    if not _RAW_SLOTS.acquire(timeout=0.8):
        return None
    try:
        raw = _verified_raw(store, row, config, RAW_IMAGE_BYTES)
        if raw is None:
            return None
        with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "WEBP", "BMP", "TIFF", "GIF"]) as source:
            if not 0 < source.width * source.height <= RAW_IMAGE_PIXELS:
                return None
            # Only the first frame; preserve transparency and EXIF orientation.
            borrowed = False
            if (os.environ.get("AUTOFIND_BORROW_PREVIEW_PIXELS", "0") == "1"
                    and source.width * source.height >= _PREVIEW_BORROW_MIN_PIXELS):
                try:
                    from inspect import signature

                    borrowed = "in_place" in signature(ImageOps.exif_transpose).parameters
                except (TypeError, ValueError):
                    pass  # older or wrapped Pillow implementation: keep copied path
            if borrowed:
                # This decoded image is private to the verified raw request.
                # In-place EXIF handling avoids a second full decoded bitmap.
                ImageOps.exif_transpose(source, in_place=True)
                image = source
            else:
                image = ImageOps.exif_transpose(source)
            image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            rgba = image.convert("RGBA")
            try:
                output = io.BytesIO()
                rgba.save(output, format="PNG", compress_level=1)
                data = output.getvalue()
            finally:
                rgba.close()
                if image is not source:
                    image.close()
        if not _same_generation(store, row):
            return None
        if _sealed(store) or _blocked(row["path"], config):
            return None
        return data
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError):
        return None
    finally:
        _RAW_SLOTS.release()


def thumbnail(open_store, file_id: int, config=None, *, preview: bool = False, native: bool = False) -> bytes | None:
    store = open_store()
    try:
        row = store.file_by_id(file_id)
        if row is None or row["kind"] != "image" or _blocked(row["path"], config):
            return None
        try:
            cached = store.thumb(file_id)
        except vault_mod.VaultError:
            return None
        # Cached reads stay on the fast path (no raw decoding). Recheck the
        # row once because a concurrent writer may replace this file ID
        # between the metadata lookup and the cached thumbnail lookup.
        if cached and not (preview or native):
            return cached if _same_generation(store, row) and not _blocked(row["path"], config) else None
        sealed = _sealed(store)
        if sealed:
            data = cached
        else:
            edge = PREVIEW_EDGE if preview else min(PREVIEW_EDGE, max(1, int(config.thumb_size if config else 320)))
            data = _raw_image(store, row, config, edge) or cached
        # A refused raw decode must not turn into a bypass via the cached
        # fallback when a privacy/index/sealing change occurred during hover.
        if not data or _blocked(row["path"], config) or not _same_generation(store, row):
            return None
        if not sealed and _sealed(store):
            return None
        return data
    finally:
        store.close()


def image_page(open_store, limit: int, offset: int, thumb_url, config=None) -> dict:
    store = open_store()
    try:
        rows = store.image_rows(limit, offset)
        return {
            "images": [
                {
                    "file_id": row["file_id"],
                    "path": row["path"],
                    "name": row["path"].rsplit("\\", 1)[-1].rsplit("/", 1)[-1],
                    "width": row["width"],
                    "height": row["height"],
                    "thumb": thumb_url(row["file_id"]),
                    "ocr": _visible_ocr_preview(store, row, config),
                }
                for row in rows
                if row["file_id"] is not None
            ]
        }
    finally:
        store.close()


def _visible_ocr_preview(store, row, config) -> str:
    if _blocked(row["path"], config):
        return ""
    try:
        return _ocr_preview(store._unseal_text(row["ocr_text"]))
    except vault_mod.VaultError:
        # Keep metadata for other images available even when one OCR field is
        # sealed and unreadable.
        return ""


def _ocr_preview(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")[:180]
    return str(value)[:180]


def ocr_boxes(open_store, file_id: int, query: str, config=None, *, search_query: bool = False) -> dict:
    import json

    store = open_store()
    try:
        row = store.conn.execute(
            # A LEFT JOIN to the compact files view materializes the whole
            # index in SQLite. This correlated primary-key lookup preserves
            # the canonical path (and orphan fallback) for just this image.
            "SELECT i.ocr_boxes, i.width, i.height, "
            "coalesce((SELECT f.path FROM files f WHERE f.id=i.file_id), i.path) AS path "
            "FROM images i WHERE i.file_id = ?",
            (file_id,),
        ).fetchone()
        if not row:
            return {"boxes": [], "width": 0, "height": 0}
        empty = {"boxes": [], "width": row["width"], "height": row["height"]}
        if not row["ocr_boxes"] or _blocked(row["path"], config):
            return empty
        try:
            boxes = json.loads(store._unseal_text(row["ocr_boxes"]))
        except (ValueError, TypeError, vault_mod.VaultError):
            return empty
        if not isinstance(boxes, list):
            return empty
        boxes = [
            box for box in boxes
            if isinstance(box, dict) and isinstance(box.get("text"), str)
        ]
        if search_query and query:
            from .query import understand

            parsed = understand(query)
            # This is visual highlighting, not a document-level match test.
            # OCR engines often emit one box per word, even for quoted phrases.
            # Highlight positive OCR/content/general words, not filter syntax
            # or excluded terms. Keep the historical literal mode for word clicks.
            texts = [*parsed.ocr_terms, *(term.text for term in parsed.terms
                                         if term.field in ("any", "content"))]
            needles = {word.lower() for text in texts for word in text.split()}
            matching = []
            for box in boxes:
                lowered = box["text"].lower()
                if any(needle in lowered for needle in needles):
                    matching.append(box)
        else:
            matching = [box for box in boxes if query and query in box["text"].lower()]
        return {
            "boxes": matching if query else boxes,
            "width": row["width"],
            "height": row["height"],
        }
    finally:
        store.close()


def similar_image_page(open_store, visual, file_id: int, thumb_url) -> dict:
    from .search import similar_images

    store = open_store()
    try:
        hits = similar_images(store, visual, file_id, limit=12)
        return {
            "images": [
                {
                    "file_id": hit.file_id,
                    "path": hit.path,
                    "name": hit.name,
                    "score": hit.score,
                    "thumb": thumb_url(hit.file_id),
                }
                for hit in hits
            ]
        }
    finally:
        store.close()


def file_preview(open_store, file_id: int, limit: int, requested_query: str, thumb_url, config=None) -> dict | None:
    from .search import make_snippet

    store = open_store()
    try:
        row = store.file_by_id(file_id)
        if row is None:
            return None
        image = store.image_by_file_id(file_id) if row["kind"] == "image" else None
        usage = store.conn.execute(
            "SELECT opens FROM usage WHERE file_id = ?", (file_id,)
        ).fetchone()
        exists = Path(row["path"]).is_file()
        blocked = _blocked(row["path"], config)
        sealed = _sealed(store)
        reason = "privacy" if blocked else None
        text = ""
        text_truncated = False
        if not blocked:
            try:
                # Refuse very large indexed blobs before decompressing them on
                # a hover. The ordinary result/query path is unchanged.
                meta = store.conn.execute(
                    "SELECT raw_len, length(data) FROM file_texts WHERE hash=(SELECT text_hash FROM files WHERE id=?)",
                    (file_id,),
                ).fetchone()
                if meta is not None and (int(meta[0] or 0) > INDEX_TEXT_CHARS or int(meta[1] or 0) > INDEX_TEXT_BYTES):
                    reason = "too_large"
                elif (not requested_query and os.environ.get("AUTOFIND_BOUNDED_HOVER_TEXT", "0") == "1"
                      and meta is not None and int(meta[0] or 0) >= 65536 and limit >= 0):
                    text, total = store.file_text_head(file_id, limit)
                    text_truncated = total > len(text)
                else:
                    full_text = store.file_text(file_id)
                    text = make_snippet(full_text, requested_query, window=limit) if requested_query else full_text[:limit]
                    text_truncated = len(full_text) > len(text)
            except vault_mod.VaultError:
                reason = "locked"
        # Intentionally do not invoke PDF/office/archive/media extractors on a
        # hover, and don't defeat the user's skip-content policy. Small plain
        # text/code with verified indexed identity may be previewed safely.
        if not text and reason is None and not sealed and row["kind"] in {"text", "code"}:
            from .extract.plain import extract_plain_bytes
            skip = config.content_skip_over_mb if config is not None else 0
            if not skip or row["size"] <= skip * 1024 * 1024:
                if _RAW_SLOTS.acquire(timeout=0.8):
                    try:
                        raw = _verified_raw(store, row, config, RAW_TEXT_BYTES)
                        if raw is not None:
                            full_text = extract_plain_bytes(raw)
                            text = make_snippet(full_text, requested_query, window=limit) if requested_query else full_text[:limit]
                            text_truncated = len(full_text) > len(text)
                    finally:
                        _RAW_SLOTS.release()
        image_preview = None
        if row["kind"] == "image" and not blocked:
            ocr_text = ""
            if image is not None:
                try:
                    value = store._unseal_text(image["ocr_text"])
                    if isinstance(value, (bytes, bytearray)):
                        value = value.decode("utf-8", "replace")
                    ocr_text = str(value or "")[:INDEX_TEXT_CHARS]
                except vault_mod.VaultError:
                    reason = "locked"
            image_preview = {
                "width": image["width"] if image is not None else 0,
                "height": image["height"] if image is not None else 0,
                "thumb": thumb_url(file_id),
                "ocr": make_snippet(ocr_text, requested_query, window=limit) if requested_query else ocr_text[:limit],
            }
            if image is None and reason is None and (sealed or not exists):
                reason = "not_indexed" if sealed else "missing"
        elif not text and reason is None:
            reason = ("missing" if not exists else "unsupported" if row["kind"] in {"other", "audio", "video"}
                      else "not_indexed")
        return {
            "file_id": file_id,
            "path": row["path"],
            "name": row["path"].rsplit("\\", 1)[-1].rsplit("/", 1)[-1],
            "kind": row["kind"],
            "size": row["size"],
            "mtime": row["mtime"],
            "opens": int(usage["opens"]) if usage else 0,
            "exists": exists,
            "text": text,
            "truncated": text_truncated,
            "image": image_preview,
            "preview_reason": reason,
        }
    finally:
        store.close()
