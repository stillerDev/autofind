"""Opt-in bounded RAM-only negative-content index. Never stores plaintext on disk."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import struct
import threading
import zlib
from bisect import bisect_right
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING

from . import vault
from .lazynp import np

if TYPE_CHECKING:
    from .store import Store

# One process-wide cache. Fixed arrays and byte buffer avoid doubling allocations
# on growth. Remaining headroom covers per-document decode (bounded below),
# temporary query arrays, Python and sqlite row objects. Not a process RSS limit.
BUDGET = 64 * 1024 * 1024
BLOB_LIMIT = 24 * 1024 * 1024
MAX_FILES = 200_000
MAX_DOC_CHARS = 256 * 1024
MAX_COMPRESSED = 2 * 1024 * 1024
MIN_CANDIDATES = 2048
MAX_NEEDLE_CHARS = 4096


@dataclass
class Snapshot:
    owner: Store
    stamp: tuple
    blob: bytearray
    used: int
    ids: np.ndarray
    offsets: np.ndarray
    fingerprint: bytes


# Global single cache; lock order: BM25 -> PACKED -> text-data (if needed).
# Packed scanning and construction never acquire BM25. Contenders fall back
# to canonical streaming instead of waiting for a cold cache.
LOCK = threading.RLock()
_active: Snapshot | None = None


def clear(owner: Store | None = None) -> None:
    """Caller holds LOCK (including vault install and seal)."""
    global _active
    if _active is not None and (owner is None or _active.owner is owner):
        _active = None


def identity(path: Path) -> tuple | None:
    try:
        f = path.stat()
        return (str(path.resolve()), f.st_dev, f.st_ino)
    except OSError:
        return None


def stamp(store: Store) -> tuple | None:
    # Metadata direct read regardless of Store's cached sealed flag. A loaded
    # key is also disqualifying, even for an unrelated unsealed database.
    if vault.current() is not None or store.sealed or store.get_meta("sealed") not in (None, "0"):
        return None
    if store.conn.in_transaction:
        return None
    file_id = identity(store.path)
    if file_id is None or file_id != store._packed_file_identity:
        return None
    clock = store.generation_token("content")
    if clock is not None and not clock[4]:
        return ("clock", clock)
    from . import store_generation
    if store_generation.tracking_present(store.conn):
        return None  # tracked but unverified: canonical fallback, never reuse
    return (file_id,
            store.conn.execute("PRAGMA data_version").fetchone()[0],
            store.conn.total_changes, store.conn.execute("PRAGMA schema_version").fetchone()[0],
            store.get_meta("bm25_content_revision"))


def decode(row) -> str:
    """Support current canonical block format only; refuse malformed/legacy data."""
    if row["hash"] is None:
        return ""
    data = row["data"]
    raw_len = int(row["raw_len"])
    size = int(row["block_size"])
    if size != 16384 or raw_len > MAX_DOC_CHARS or raw_len < 0:
        raise ValueError("unsupported text layout")
    if len(data) > MAX_COMPRESSED or data.startswith(b"AFS1"):
        raise ValueError("unsupported data")
    offsets = row["offsets"]
    if len(offsets) != 4 * (1 + (raw_len + size - 1) // size):
        raise ValueError("invalid offsets")
    points = struct.unpack(f"={len(offsets)//4}i", offsets)
    if points[0] != 0 or points[-1] != len(data):
        raise ValueError("invalid offsets")
    parts = []
    remaining = raw_len
    for start, stop in pairwise(points):
        if not 0 <= start < stop <= len(data):
            raise ValueError("invalid span")
        chars = min(remaining, size)
        d = zlib.decompressobj()
        block = d.decompress(data[start:stop], chars * 4 + 1)
        if not d.eof or d.unconsumed_tail or d.unused_data or len(block) > chars * 4:
            raise ValueError("invalid compressed text")
        text = block.decode("utf-8")
        if len(text) != chars:
            raise ValueError("invalid character count")
        parts.append(text)
        remaining -= chars
    return "".join(parts)


def rows_for_snapshot(store: Store):
    return store.conn.execute(
        "SELECT f.id,t.hash,t.raw_len,t.block_size,t.offsets,t.data "
        "FROM files f LEFT JOIN file_texts t ON t.hash=f.text_hash ORDER BY f.id"
    )


def bounded_count(store: Store) -> int | None:
    if store.get_meta("sealed") not in (None, "0") or vault.current() is not None:
        return None
    count = int(store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
    if not 0 < count <= MAX_FILES:
        return None
    text_count, total_bytes, max_bytes, max_chars, max_offsets, min_hash, max_hash, min_block, max_block = store.conn.execute(
        "SELECT COUNT(*),coalesce(SUM(length(data)),0),coalesce(MAX(length(data)),0),"
        "coalesce(MAX(raw_len),0),coalesce(MAX(length(offsets)),0),"
        "coalesce(MIN(length(hash)),32),coalesce(MAX(length(hash)),32),"
        "coalesce(MIN(block_size),16384),coalesce(MAX(block_size),16384) FROM file_texts"
    ).fetchone()
    if (text_count > MAX_FILES or total_bytes > BUDGET or max_bytes > MAX_COMPRESSED
            or max_chars > MAX_DOC_CHARS or max_offsets > 1024
            or min_hash != 32 or max_hash != 32 or min_block != 16384 or max_block != 16384):
        return None
    return count


def hash_row(digest, row) -> None:
    # Observe exact content bytes, not just an application-managed content hash
    # or epoch that an external SQLite writer could leave unchanged. Frame fields
    # so missing rows and distinct concatenations cannot collide structurally.
    fid, text_hash, raw_len, block_size, offsets, data = row
    if text_hash is None:
        digest.update(struct.pack("<qB", fid, 0))
        return
    if not isinstance(text_hash, bytes) or not isinstance(offsets, bytes) or not isinstance(data, bytes):
        raise TypeError("unsupported text row")
    digest.update(struct.pack("<qBqqIII", fid, 1, raw_len, block_size,
                              len(text_hash), len(offsets), len(data)))
    digest.update(text_hash)
    digest.update(offsets)
    digest.update(data)


def exact_fingerprint(store: Store) -> bytes:
    # Sequential scans avoid a random content-table lookup per file. Include
    # every mapping and every actual compressed text row, even orphan rows.
    digest = hashlib.sha256()
    digest.update(struct.pack("<q", store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]))
    for fid, text_hash in store.conn.execute("SELECT id,text_hash FROM files ORDER BY id"):
        digest.update(struct.pack("<qB", fid, text_hash is not None))
        if text_hash is not None:
            if not isinstance(text_hash, bytes) or len(text_hash) != 32:
                raise ValueError("unsupported text hash")
            digest.update(text_hash)
    digest.update(b"\xfftextrows")
    for row in store.conn.execute(
        "SELECT rowid,hash,raw_len,block_size,offsets,data FROM file_texts ORDER BY rowid"
    ):
        hash_row(digest, row)
    return digest.digest()


def revalidate(store: Store, cache: Snapshot, key: tuple) -> bool:
    # A history write changes data_version, not document bytes. Verify all
    # actual compressed rows in a read snapshot before permitting reuse.
    # No generic data_version event is ignored, even after direct SQL edits.
    if key[0] == "clock" or cache.stamp[0] == "clock":
        return False  # a changed durable content generation requires rebuild
    if key[0] != cache.stamp[0] or key[-2:] != cache.stamp[-2:]:
        return False
    store.conn.execute("BEGIN")
    try:
        if bounded_count(store) != len(cache.ids):
            return False
        valid = exact_fingerprint(store) == cache.fingerprint
    finally:
        store.conn.rollback()
    return valid and stamp(store) == key


def build(store: Store, key: tuple) -> Snapshot | None:
    # Explicit read snapshot while constructing; data_version is rechecked
    # after releasing it, so a concurrent external commit invalidates the build.
    store.conn.execute("BEGIN")
    try:
        # Metadata inside the snapshot, before touching any stored contents.
        count = bounded_count(store)
        if count is None:
            return None
        # The cache budget includes fixed allocations, worst-case decode and
        # query arrays; never allocate proportional to the compressed payload.
        capacity = BLOB_LIMIT
        if capacity + count * 64 + 12 * MAX_DOC_CHARS + 4 * MAX_COMPRESSED > BUDGET:
            return None
        blob = bytearray(capacity)
        ids = np.empty(count, dtype=np.int64)
        offsets = np.empty(count, dtype=np.int64)
        used = 0
        n = 0
        for n, row in enumerate(rows_for_snapshot(store), 1):
            encoded = decode(row).lower().encode("utf-8")
            end = used + len(encoded)
            if n > count or end + 1 > capacity:
                return None
            ids[n-1] = int(row["id"])
            offsets[n-1] = used
            blob[used:end] = encoded
            used = end + 1  # the bytearray is zero-filled, delimiter prevents cross-doc matches
        if n != count:
            return None
        if capacity - used > 4 * 1024 * 1024 and (
            capacity + used + count * 64 + 12 * MAX_DOC_CHARS + 4 * MAX_COMPRESSED <= BUDGET
        ):
            blob = blob[:used]
        fingerprint = b"" if key[0] == "clock" else exact_fingerprint(store)
        return Snapshot(store, key, blob, used, ids, offsets, fingerprint)
    finally:
        store.conn.rollback()


def allowed_mask(store: Store, ids: np.ndarray, terms: list[str]) -> np.ndarray | None:
    """Return exact negative-content mask or None for canonical fallback.

    Only called under the dedicated packed cache lock, from filter-only sorted listings.
    Store ownership avoids sharing SQLite data_version values across readers.
    """
    global _active
    if os.environ.get("AUTOFIND_RAM_FILTER", "0") != "1":
        clear()
        return None
    if not store.readonly or len(ids) < MIN_CANDIDATES or len(ids) > MAX_FILES:
        return None
    try:
        if not terms or sum(map(len, terms)) > MAX_NEEDLE_CHARS or any(not t or "\0" in t for t in terms):
            return None
        needles = [t.lower().encode("utf-8") for t in terms]
        key = stamp(store)
        if key is None:
            clear()
            return None
        if _active is not None:
            if _active.owner is not store and not (key[0] == "clock" and _active.stamp == key):
                clear()
                return None
            if _active.stamp != key:
                if not revalidate(store, _active, key):
                    clear()
                    return None
                _active.stamp = key
        if _active is None:
            candidate = build(store, key)
            if candidate is None or stamp(store) != key:
                return None
            _active = candidate
        cache = _active
        bad = np.zeros(len(cache.ids), dtype=np.bool_)
        for needle in needles:
            start = 0
            while start < cache.used:
                hit = cache.blob.find(needle, start, cache.used)
                if hit < 0:
                    break
                doc = bisect_right(cache.offsets, hit) - 1
                bad[doc] = True
                # One hit per document is sufficient, even for one-letter
                # terms. Never pay Python loop overhead for repeated hits.
                start = int(cache.offsets[doc+1]) if doc+1 < len(cache.ids) else cache.used
        pos = np.searchsorted(cache.ids, ids)
        if (pos >= len(cache.ids)).any() or not np.array_equal(cache.ids[pos], ids):
            clear()
            return None
        result = ~bad[pos]
        if stamp(store) != key:
            clear()
            return None
        return result
    except (MemoryError, UnicodeError, OSError, ValueError, TypeError, sqlite3.Error, zlib.error, struct.error):
        clear()
        return None
