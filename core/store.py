"""SQLite storage: metadata, FTS5 full text, image records and file vectors.

Everything lives in one file in WAL mode. Since schema v9 the text of a
document is stored **once** — a zlib-compressed blob in `file_texts`, shared by
every file with the same content — and a chunk is only a span into it
`(file_id, ord, start, len)`. That removed the second copy of the corpus that
the chunk table used to carry (~322 MB here) and let the full-text index be
contentless, so it stores postings and nothing else.

Vectors are one binary row per file (`file_vectors`, 48 bytes at 384 dims) and
are searched by brute force in numpy: 14 000 rows is a 5 MB matvec, cheaper
than any index would be. See `core.filevec`.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import struct
import threading
import time
import zlib
from array import array
from bisect import bisect_right
from collections import Counter, OrderedDict
from collections.abc import Callable, Collection, Container, Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date
from functools import lru_cache, wraps
from itertools import pairwise
from pathlib import Path
from sys import getsizeof
from typing import Any, cast
from urllib.parse import quote

from . import bm25 as bm25mod
from . import filevec, packed_content, store_generation
from . import store_file_vectors as file_vector_store
from . import store_image_vectors as image_vector_ops
from . import store_personal as personal_store
from . import store_sealed as sealed_store
from . import vault as vault_mod
from . import vectors as vecstore
from .chunker import chunk_spans, normalize
from .cjk import cjk_bigrams
from .config import MAX_TEXT_FIELD_CHARS
from .lazynp import np
from .store_bm25_cache import clear_cache as _clear_bm25_cache
from .store_metadata import get_meta as _get_meta
from .store_metadata import get_meta_if_available as _meta
from .store_metadata import iter_file_path_rows
from .store_metadata import set_meta as _set_meta
from .store_migrations import upgrade_readonly_database
from .store_personal import reraises_unless_missing as _reraises_unless_missing
from .store_schema import SCHEMA
from .store_text_codec import TEXT_BLOCK_CHARS as TEXT_BLOCK_CHARS
from .store_text_codec import pack_text as _pack_text
from .store_text_codec import unpack_text as _unpack_text

_TYPO_CACHE_TERMS = 128
_TYPO_CACHE_MIN_ROWS = 128
_TYPO_CACHE_TERM_CHARS = 128

try:
    from afmask import char_mask_lowered as _rust_char_mask_lowered
except ImportError:
    _rust_char_mask_lowered = None

_BM25: dict = {"key": None, "index": None, "building_fp": None}
FTS_WRITE_BATCH_ROWS = 4096
_FTS_REBUILD_BATCH_BYTES = 8 * 1024 * 1024
# Same line breaks as str.splitlines(), including Unicode line separators.
_EMAIL_LINE_BREAKS = r"\n\r\v\f\x1c-\x1e\x85\u2028\u2029"
_EMAIL_HEADER = re.compile(
    rf"(?:\A|[{_EMAIL_LINE_BREAKS}])((?:from:|subject:)[^{_EMAIL_LINE_BREAKS}]*)",
    re.IGNORECASE | re.ASCII,
)


def _email_headers_match(text: str, froms: Sequence[str], subjects: Sequence[str]) -> bool:
    # Python lower() maps no non-ASCII letter to any letter in from/subject.
    # Lower the complete matched line (including the header key) so contextual
    # Greek sigma follows the same casing as the original full-message lower.
    # The splitlines separators all break that casing context.
    pending_from, pending_subject = set(froms), set(subjects)
    for match in _EMAIL_HEADER.finditer(text):
        line = match.group(1).lower()
        if line.startswith("from:"):
            header = line[5:].strip()
            pending_from = {value for value in pending_from if value not in header}
        else:
            header = line[8:].strip()
            pending_subject = {value for value in pending_subject if value not in header}
        if not pending_from and not pending_subject:
            return True
    return not pending_from and not pending_subject


# Reentrant: the sealed fallback rebuild runs while inram_bm25 still holds
# this lock, and _build publishes its result under the same lock.
_BM25_LOCK = threading.RLock()
_FILEVEC_CACHE = file_vector_store.CACHE
_FILEVEC_LOCK = file_vector_store.LOCK


def _publish_bm25_index_locked(index) -> None:
    """Track actual ranker replacement separately from the build generation."""
    if _BM25.get("index") is not index:
        _BM25["publication"] = int(_BM25.get("publication", 0)) + 1
    _BM25["index"] = index


def bm25_response_token() -> tuple[int, int] | None:
    """Cache generation + publication, or no proof while the ranker swaps.

    FTS5 and in-memory BM25 can rank the same corpus differently. A cache
    entry from the cold ranker must therefore expire on warm publication,
    even though SQLite data_version is unchanged. Never wait behind a sidecar
    write merely to check a response-cache key.
    """
    if not _BM25_LOCK.acquire(blocking=False):
        return None
    try:
        return (int(_BM25.get("generation", 0)), int(_BM25.get("publication", 0)))
    finally:
        _BM25_LOCK.release()


def clear_bm25_cache() -> None:
    """Drop the cached ranker and release its sidecar file handle."""
    _clear_bm25_cache(_BM25, _BM25_LOCK, bm25mod.SealedSegmentBM25)

# Decrypted `file_texts` blobs. A content hash from SQLite is not authenticated.
# Cache only bytes already authenticated by this exact Vault instance.
_DATA_CACHE: OrderedDict[tuple[object, bytes] | str, bytes] = OrderedDict()
_DATA_CACHE_LOCK = threading.Lock()
# A warm server re-decrypts a blob in ~0.2 ms, so a 12 MB plaintext window is
# enough to absorb result pages without pinning tens of MB of document text.
_DATA_CACHE_MAX_BYTES = 12 * 1024 * 1024   # plaintext bytes, not ciphertext
_DATA_CACHE_MAX_ENTRIES = 8192

# `re:` queries run user-supplied patterns over stored document text. Python's
# re has no timeout, so a pattern like `(a+)+$` on a large document pins a core
# forever. Reject the shapes that cause catastrophic backtracking and bound
# both the pattern and the total text one request may scan.
MAX_REGEX_PATTERN = 256
MAX_REGEX_SCAN_BYTES = 64 * 1024 * 1024
REGEX_TEXT_CACHE_BYTES = 4 * 1024 * 1024
REGEX_TEXT_CACHE_FILES = 16_384
MAX_REGEX_QUANTIFIERS = 16
MAX_REGEX_GROUPS = 16
_NESTED_QUANTIFIER = re.compile(r"\([^)]{0,80}(?:\*|\+|\{[^}]*\})[^)]{0,80}\)\s*(?:\*|\+|\?|\{)")
# A quantified group followed by another quantifier on a sibling group is
# exponential too, e.g. `(a+)(b+)+$` — the first guard only sees nesting.
_ADJACENT_QUANTIFIED = re.compile(r"\([^)]*[+*][^)]*\)\s*(?:\(|\[)?[^)]*[+*]")
_HUGE_REPEAT = re.compile(r"\{(\d+)(?:,(\d*))?\}")
# Ambiguous alternatives repeated together may backtrack exponentially even
# without an inner quantifier, e.g. (a|aa)+$. Reject repeated alternation
# conservatively; the Python stdlib matcher has no timeout.
_REPEATED_ALTERNATIVE = re.compile(r"\([^)]*\|[^)]*\)\s*\)*\s*(?:\*|\+|\{)")


def _regex_is_unsafe(pattern: str) -> bool:
    if len(pattern) > MAX_REGEX_PATTERN:
        return True
    if pattern.count("(") > MAX_REGEX_GROUPS or pattern.count("[") > MAX_REGEX_GROUPS:
        return True
    if (_NESTED_QUANTIFIER.search(pattern) or _ADJACENT_QUANTIFIED.search(pattern)
            or _REPEATED_ALTERNATIVE.search(pattern)):
        return True
    quantifiers = sum(pattern.count(ch) for ch in "*+?")
    if quantifiers > MAX_REGEX_QUANTIFIERS:
        return True
    for match in _HUGE_REPEAT.finditer(pattern):
        for group in match.groups():
            if group and int(group) > 4096:
                return True
    return False


def _data_cache_get(key: tuple[object, bytes] | str) -> bytes | None:
    with _DATA_CACHE_LOCK:
        blob = _DATA_CACHE.get(key)
        if blob is not None:
            _DATA_CACHE.move_to_end(key)
        return blob


def _data_cache_put(key: tuple[object, bytes] | str, blob: bytes) -> None:
    with _DATA_CACHE_LOCK:
        if key in _DATA_CACHE:
            return
        _DATA_CACHE[key] = blob
        if len(_DATA_CACHE) > _DATA_CACHE_MAX_ENTRIES:
            # The byte budget still applies after an entry-count eviction —
            # returning here used to make the 12 MB limit dead past 8192 rows.
            _DATA_CACHE.popitem(last=False)
        # Recompute the byte total on insertion; both budgets must apply.
        total = 0
        for cached in _DATA_CACHE.values():
            total += len(cached)
        while total > _DATA_CACHE_MAX_BYTES and _DATA_CACHE:
            _, evicted = _DATA_CACHE.popitem(last=False)
            total -= len(evicted)


# Inflated blocks, keyed by the exact compressed block bytes. A row digest
# or block index alone cannot establish that the current bytes are unchanged.
_BLOCK_CACHE: OrderedDict[bytes, str] = OrderedDict()
_BLOCK_CACHE_MAX_ENTRIES = 256
_SCAN_BLOCK_CACHE_ENTRIES = 32


def clear_text_caches() -> None:
    """Release the process-wide plaintext caches, including decoded snippets."""
    with packed_content.LOCK:
        packed_content.clear()
    with _DATA_CACHE_LOCK:
        _DATA_CACHE.clear()
        _BLOCK_CACHE.clear()


# The in-RAM BM25 is a trade, not a free win: on a 298k-chunk index it took
# 35-37 s to build and ~1.5 GB, and its query time was a wash against FTS5
# (faster on rare multi-word queries, slower on common single words) while the
# build thread stole the GIL from the first query. Long-lived surfaces (the app
# server, the MCP server) keep it; one-shot CLI searches pass `ram_bm25=False`
# so a single query never starts a 35 s build the process will not outlive.
# Set AUTOFIND_RAM_BM25=0 to turn it off everywhere.
_RAM_BM25_ENABLED = os.environ.get("AUTOFIND_RAM_BM25", "1").strip().lower() not in {
    "0",
    "false",
    "no",
    "off",
}
# Below this many chunks FTS5 answers in microseconds and a background build
# would write sidecars it cannot outlive (a fixture's temp dir is removed while
# the build thread still holds a mmap). The RAM index is for real corpora.
INRAM_BM25_MIN_CHUNKS = 1_000
# How long a search may wait for a rebuild that is already running. Small
# corpora finish inside this and get a complete answer; large ones answer
# degraded instead of pinning the request thread for the ~85 s a 763k-chunk
# tokenization takes.
BM25_QUERY_WAIT_S = 1.0


# Columns added after the first release. `files.name` and `files.char_mask` are
# denormalised on purpose: fuzzy name matching scans every file, and computing
# a basename and a 64-bit bloom per row in Python for 100k files costs more than
# storing 20 bytes once.
FILE_COLUMNS = {
    "name": "TEXT",
    "char_mask": "INTEGER DEFAULT 0",
    # The date the document itself claims (a receipt's printed date), ISO or
    # NULL until a re-index reads one. mtime is when the file landed on disk.
    "doc_date": "TEXT",
}

# The v9 pointer from a file to its (shared, compressed) text. Kept out of
# FILE_COLUMNS so adding it does not trigger the name/char_mask backfill.
TEXT_COLUMNS = {"text_hash": "TEXT"}
# Block compression metadata for `file_texts` (see `_pack_text`); older rows
# have `block_size = 0` and are repacked once on open.
TEXT_BLOCK_COLUMNS = {"block_size": "INTEGER NOT NULL DEFAULT 0",
                      "offsets": "BLOB NOT NULL DEFAULT x''"}

IMAGE_COLUMNS = {
    "file_id": "INTEGER",
    "width": "INTEGER",
    "height": "INTEGER",
    "size": "INTEGER",
    "mtime": "REAL",
    "ocr_text": "TEXT",
    "ocr_boxes": "TEXT",
    "ocr_engine": "TEXT",
    # 64-bit dHash, written at index time: screenshot bursts are collapsed by
    # comparing it against neighbours in the same folder.
    "phash": "INTEGER",
}


def char_mask(text: str) -> int:
    """64-bit character-presence bloom for the fuzzy prefilter.

    A candidate can only match a subsequence query if it contains every
    character of that query, so one AND per file rejects most of the corpus
    before the expensive matcher runs. Collisions are harmless: the mask only
    produces false positives, never false negatives.
    """
    if _rust_char_mask_lowered is not None:
        return int(_rust_char_mask_lowered(text.lower()))
    mask = 0
    for ch in text.lower():
        if "a" <= ch <= "z":
            bit = ord(ch) - 97
        elif "0" <= ch <= "9":
            bit = 26 + ord(ch) - 48
        elif ch == "_":
            bit = 36
        elif ch == "-":
            bit = 37
        elif ch == ".":
            bit = 38
        elif ch in "/\\":
            bit = 39
        elif ch == " ":
            bit = 40
        else:
            bit = 41 + (ord(ch) % 21)
        # 63 bits, not 64: SQLite integers are signed, so bit 63 would turn the
        # value into a REAL and break the bitwise AND.
        mask |= 1 << (bit % 63)
    return mask


def basename(path: str) -> str:
    return path.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]


def _split_path(path: str) -> tuple[str, str]:
    """(directory prefix, basename) of an absolute path.

    The directory keeps no trailing separator, so `dirs.path || '\\' || name`
    reproduces the original string byte-for-byte; both separators are honoured
    because imports may hand over forward slashes."""
    text = str(path)
    cut = max(text.rfind("\\"), text.rfind("/"))
    if cut < 0:
        return "", text
    return text[:cut], text[cut + 1:]


def _best_copy(items: Sequence[dict], prefer_size: bool = False) -> dict:
    """The copy to keep in a duplicate group.

    A path in a temp folder or a download folder is the copy that was made by
    accident; a shallow path is easier to find; the newest copy is the one that
    was edited last. For documents the largest copy comes first because a
    truncated export is often the smaller twin.
    """

    def rank(item: dict):
        path = str(item.get("path") or "").replace("\\", "/").lower()
        accidental = sum(
            2 for marker in ("/temp/", "/tmp/", "/appdata/", "/downloads/", "$recycle.bin")
            if marker in path
        )
        size = -int(item.get("size") or 0) if prefer_size else 0
        return (accidental, size, path.count("/"), -float(item.get("mtime") or 0.0))

    return min(items, key=rank)


# Opt-in 64k keeps medium document vocabularies warm while bounding
# retained Python objects after a high-cardinality duplicate scan.
@lru_cache(maxsize=(1 << 16) if os.environ.get("AUTOFIND_BOUNDED_SIMHASH_CACHE") == "1" else (1 << 18))
def _word_hash(word: str) -> int:
    """Stable 64-bit hash of one word, shared by every shingle that contains it."""
    return int.from_bytes(
        hashlib.blake2b(word.encode("utf-8"), digest_size=8).digest(), "big"
    )


def _simhash(text: str) -> int:
    """64-bit SimHash over three-word shingles; 0 when there is too little text.

    A shingle's value is mixed from the cached hashes of its three words instead
    of hashing the joined string: the blake2b cost is paid once per *distinct
    word*, not once per shingle, and the 64-bit vote runs over numpy columns
    rather than a Python bit loop. The result is a different (but equally stable
    and well-distributed) fingerprint than the old per-shingle digest; grouping
    near-identical documents is the same in practice, and a 4 000-document scan
    drops from ~13 s to ~1 s.
    """
    words = re.findall(r"\w+", text.lower())
    if len(words) < 12:
        return 0
    count = len(words) - 2
    hashes = np.fromiter(
        (_word_hash(word) for word in words), dtype=np.uint64, count=len(words)
    )
    values = hashes[:-2] * np.uint64(0x9E3779B97F4A7C15)
    values ^= hashes[1:-1] * np.uint64(0xC2B2AE3D27D4EB4F)
    values ^= hashes[2:] * np.uint64(0x165667B19E3779F9)
    values ^= values >> np.uint64(30)
    values *= np.uint64(0xBF58476D1CE4E5B9)
    values ^= values >> np.uint64(27)
    values *= np.uint64(0x94D049BB133111EB)
    values ^= values >> np.uint64(31)
    bits = np.unpackbits(values.view(np.uint8).reshape(-1, 8), axis=1)
    ones = bits.sum(axis=0, dtype=np.int64)
    out = 0
    for bit in range(64):
        if int(ones[bit]) * 2 > count:
            out |= 1 << bit
    return out


def normalize_path(path: str) -> str:
    """One spelling for a path: forward slashes, no trailing slash, casefolded.

    Windows is case-insensitive and accepts both separators, so `C:\\Docs\\a.PDF`
    and `c:/docs/a.pdf` are the same file and must compare equal. Repeated
    separators are collapsed too, because a path that travelled through a JSON
    round-trip or a shell is not always spelled the way the filesystem spells it.
    """
    path = path.replace("\\", "/")
    if "//" in path:
        path = re.sub(r"/{2,}", "/", path)
    return path.rstrip("/").casefold()


def _regexp(pattern: str, value: str | None) -> bool:
    if value is None:
        return False
    try:
        return re.search(pattern, value) is not None
    except re.error:
        return False


SCHEMA_VERSION = 12

# Contentless FTS: `content=''` keeps postings only — no copy of the corpus in
# the index. `contentless_delete=1` (SQLite 3.43+) makes `DELETE FROM` work,
# which is what lets a re-index replace one file's rows without rebuilding the
# whole table; older SQLite falls back to the `'delete'` command, which needs
# the original text and is issued by `_drop_chunks_of`.
#
# No `prefix='2 3'`: the prefix index cost 126 MB of the 346 MB file here, and
# measured *slower* for ordinary terms (more pages to read). Without it a
# 3-character prefix still range-scans the term dictionary in ~10 ms, and the
# in-RAM BM25 — which answers every query once it is built — expands prefixes
# from its own vocabulary anyway.
FTS_DELETE_SQL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5("
    "text, tokenize=\"unicode61 remove_diacritics 2\", "
    "content='', contentless_delete=1)"
)
FTS_PLAIN_SQL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5("
    "text, tokenize=\"unicode61 remove_diacritics 2\", content='')"
)
# `fts5vocab` is a read-only view over the term dictionary: the typo channel
# reads it instead of keeping a 3-gram table (which cost 778 MB here).
VOCAB_SQL = "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_vocab USING fts5vocab(chunks_fts, 'col')"



def _image_vec_table(dim: int) -> str:
    """vec0 table for image vectors of one width (CLIP and the local 228-dim
    descriptor coexist in the same index)."""
    return f"vec_images_{int(dim)}"


def _image_vec_tables(conn: sqlite3.Connection) -> list[str]:
    try:
        return [
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name LIKE 'vec_images_%'"
            )
        ]
    except sqlite3.Error:
        return []


def _image_vec_delete(conn: sqlite3.Connection, image_id: int) -> None:
    for table in _image_vec_tables(conn):
        try:
            conn.execute(f"DELETE FROM {table} WHERE image_id = ?", (int(image_id),))
        except sqlite3.Error:
            pass


def _image_vec_write(conn: sqlite3.Connection, image_id: int, vector: np.ndarray) -> None:
    dim = int(vector.shape[0])
    table = _image_vec_table(dim)
    conn.execute(
        f"CREATE VIRTUAL TABLE IF NOT EXISTS {table} USING vec0("
        f"image_id INTEGER PRIMARY KEY, embedding FLOAT[{dim}] distance_metric=cosine)"
    )
    vecstore.upsert_vec_rows(conn, table, "image_id",
                             [(int(image_id), vecstore.serialize(vector))])


def _mirror_image_vectors(conn: sqlite3.Connection) -> None:
    """Mirror the image blobs into vec0, one table per vector width."""
    try:
        dims = [int(row[0]) for row in conn.execute(
            "SELECT DISTINCT dim FROM vectors WHERE owner_type='image'"
        )]
    except sqlite3.Error:
        return
    for dim in dims:
        table = _image_vec_table(dim)
        conn.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS {table} USING vec0("
            f"image_id INTEGER PRIMARY KEY, embedding FLOAT[{dim}] distance_metric=cosine)"
        )
        if os.environ.get("AUTOFIND_BOUNDED_IMAGE_MIRROR", "0") == "1":
            _mirror_image_dimension(conn, dim, table)
            continue
        rows = conn.execute(
            "SELECT owner_id, vec FROM vectors WHERE owner_type='image' AND dim = ?",
            (dim,),
        ).fetchall()
        vecstore.upsert_vec_rows(
            conn, table, "image_id",
            ((int(row[0]), vecstore.dequantize_vector(row[1], dim).tobytes()) for row in rows),
            skip_equal=True,
        )


def _mirror_image_dimension(conn: sqlite3.Connection, dim: int, table: str) -> None:
    # Keep packed rows and expanded float payloads bounded, rather than holding
    # an additional full image index beside the database pager.
    # The old list conversion finished before inserting anything. Do not leave
    # a partially mirrored dimension if a later blob is malformed.
    # Savepoint release must not commit an otherwise implicit writer transaction:
    # the Store owns the surrounding commit.
    if not conn.in_transaction:
        conn.execute("BEGIN")
    conn.execute("SAVEPOINT af_image_mirror")
    try:
        cursor = conn.execute(
            "SELECT owner_id, vec FROM vectors WHERE owner_type='image' AND dim = ?",
            (dim,),
        )
        try:
            while rows := cursor.fetchmany(1024):
                vecstore.upsert_vec_rows(
                    conn, table, "image_id",
                    ((int(row[0]), vecstore.dequantize_vector(row[1], dim).tobytes()) for row in rows),
                    skip_equal=True,
                )
        finally:
            cursor.close()
    except BaseException:
        conn.execute("ROLLBACK TO af_image_mirror")
        raise
    finally:
        conn.execute("RELEASE af_image_mirror")


def prepare_vectors(conn: sqlite3.Connection, dim: int, writable: bool = True) -> str:
    """Attach sqlite-vec and make its tables match the schema. Returns the backend.

    Only used when the caller asked for the `sqlite-vec` backend; the default
    `pack` backend needs no extension at all. Documents still live in
    `file_vectors` (one row per file, searched in RAM); vec0 mirrors the chunk
    and image vectors for SQL clients.
    """
    attached = vecstore.load(conn)
    stored = _meta(conn, vecstore.BACKEND_META)

    if not attached:
        if stored == "sqlite-vec" and writable:
            raise RuntimeError(
                "this index stores vectors in sqlite-vec but the extension is not "
                "installed. Run: pip install sqlite-vec"
            )
        return "blob"

    if not writable:
        return "sqlite-vec" if stored == "sqlite-vec" else "blob"

    vecstore.create(conn, dim)
    if stored != "sqlite-vec" or vecstore.count(conn) == 0:
        vecstore.migrate_from_blobs(conn, dim)
    _mirror_image_vectors(conn)
    _set_meta(conn, vecstore.BACKEND_META, "sqlite-vec")
    return "sqlite-vec"


VIEW_SCHEMA = "-- The `files` view is the stable read/write surface every caller has always\n-- used; the INSTEAD OF triggers keep it a table in every way that matters.\nCREATE VIEW IF NOT EXISTS files AS\n    SELECT r.id AS id,\n           d.path || '\\' || r.name AS path,\n           r.name AS name,\n           r.char_mask AS char_mask,\n           r.size AS size,\n           r.mtime AS mtime,\n           r.sha256 AS sha256,\n           r.kind AS kind,\n           r.doc_date AS doc_date,\n           r.indexed_at AS indexed_at,\n           r.text_hash AS text_hash,\n           r.dir_id AS dir_id\n    FROM file_rows r JOIN dirs d ON d.dir_id = r.dir_id;\nCREATE TRIGGER IF NOT EXISTS files_insert INSTEAD OF INSERT ON files BEGIN\n    INSERT INTO dirs(path) VALUES (substr(NEW.path, 1, length(NEW.path) - length(NEW.name) - 1))\n        ON CONFLICT(path) DO NOTHING;\n    INSERT INTO file_rows(dir_id, name, char_mask, size, mtime, sha256, kind, doc_date, indexed_at, text_hash)\n    VALUES ((SELECT dir_id FROM dirs WHERE path = substr(NEW.path, 1, length(NEW.path) - length(NEW.name) - 1)),\n            NEW.name, NEW.char_mask, NEW.size, NEW.mtime, NEW.sha256, NEW.kind,\n            NEW.doc_date, NEW.indexed_at, NEW.text_hash)\n    ON CONFLICT(dir_id, name) DO UPDATE SET\n        char_mask = excluded.char_mask, size = excluded.size, mtime = excluded.mtime,\n        sha256 = excluded.sha256, kind = excluded.kind,\n        doc_date = COALESCE(excluded.doc_date, doc_date), indexed_at = excluded.indexed_at,\n        text_hash = excluded.text_hash;\nEND;\nCREATE TRIGGER IF NOT EXISTS files_update INSTEAD OF UPDATE ON files BEGIN\n    UPDATE file_rows SET\n        name = NEW.name, char_mask = NEW.char_mask, size = NEW.size, mtime = NEW.mtime,\n        sha256 = NEW.sha256, kind = NEW.kind, doc_date = NEW.doc_date,\n        indexed_at = NEW.indexed_at, text_hash = NEW.text_hash\n    WHERE id = OLD.id;\n    -- A relocated file: the row keeps its id, the directory reference moves.\n    -- The orphan-dir cleanup is targeted at OLD.dir_id: a blanket\n    -- NOT IN (SELECT DISTINCT ...) scanned every row on every update and\n    -- turned a 1M-file index run from minutes into hours.\n    INSERT INTO dirs(path)\n        SELECT substr(NEW.path, 1, length(NEW.path) - length(NEW.name) - 1)\n        WHERE NEW.path <> OLD.path AND NEW.name IS NOT NULL\n      ON CONFLICT(path) DO NOTHING;\n    UPDATE file_rows\n        SET dir_id = (SELECT dir_id FROM dirs WHERE path = substr(NEW.path, 1, length(NEW.path) - length(NEW.name) - 1))\n        WHERE id = OLD.id AND NEW.path <> OLD.path AND NEW.name IS NOT NULL;\n    DELETE FROM dirs\n        WHERE dir_id = OLD.dir_id\n          AND (SELECT COUNT(*) FROM file_rows WHERE dir_id = OLD.dir_id) = 0;\nEND;\nCREATE TRIGGER IF NOT EXISTS files_delete INSTEAD OF DELETE ON files BEGIN\n    DELETE FROM file_rows WHERE id = OLD.id;\n    DELETE FROM dirs\n        WHERE dir_id = OLD.dir_id\n          AND (SELECT COUNT(*) FROM file_rows WHERE dir_id = OLD.dir_id) = 0;\nEND;"


def _add_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> bool:
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    added = False
    for column, sql_type in columns.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
            added = True
    return added


def _migrate_connection(conn: sqlite3.Connection) -> None:
    """Bring any index up to the current schema. Safe to run repeatedly.

    Indexes built before `name`/`char_mask` existed need one pass over them:
    eight thousand rows take well under a second, a hundred thousand a few
    seconds, once, on the first open after the upgrade.
    """
    version = 0
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.Error:
        pass
    _add_columns(conn, "images", IMAGE_COLUMNS)
    if _add_columns(conn, "file_texts", TEXT_BLOCK_COLUMNS):
        pass  # the rows are repacked right below
    # The legacy chain below assumes `files` is a real table; on a fresh v12
    # layout it is a view over dirs+file_rows and the chain must not touch it.
    layout = conn.execute("SELECT type FROM sqlite_master WHERE name = 'files'").fetchone()
    legacy_layout = bool(layout) and layout[0] == "table"
    if legacy_layout:
        if _add_columns(conn, "files", FILE_COLUMNS):
            rows = conn.execute("SELECT id, path FROM files").fetchall()
            conn.executemany(
                "UPDATE files SET name = ?, char_mask = ? WHERE id = ?",
                [(basename(row["path"]), char_mask(basename(row["path"])), row["id"]) for row in rows],
            )
        _add_columns(conn, "files", TEXT_COLUMNS)
        _repack_texts(conn)
        if version < 8:
            _quantize_vector_rows(conn)
        if version < 9:
            _migrate_v9(conn)
        if version < 10:
            _migrate_v10(conn)
        if version < 11:
            _migrate_v11(conn)
    if version < 12:
        _migrate_v12(conn)
    # Additive bookkeeping: the old `files` view/API is unchanged. Legacy
    # rows remain unknown until an actual date probe succeeds.
    _add_columns(conn, "file_rows", {
        "doc_date_checked_year": "INTEGER NOT NULL DEFAULT 0",
        "doc_date_checked_hash": "BLOB",
    })
    _ensure_fts(conn)
    if version < 9:
        # The dropped tiers (778 MB of trigram, 17 MB of CJK, the chunk text
        # column) only leave the file on a VACUUM. One pass, on the upgrade.
        try:
            conn.commit()
            conn.execute("VACUUM")
        except sqlite3.Error:
            pass
    if version != SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _quantize_vector_rows(conn: sqlite3.Connection, batch: int = 4000) -> None:
    """Rewrite legacy float32 `vectors` blobs as i8+scale (schema v8).

    The table is the source of truth every backend derives from; at float32 it
    was the largest thing in the database. Rows are streamed, so the one-time
    pass on a 300k-chunk index costs a couple of minutes, not a memory spike.
    Already-quantized rows (length dim+4) are left alone, so the pass is a
    no-op after the first run.
    """
    try:
        pending: list[tuple[bytes, int]] = []
        rewritten = 0
        cursor = conn.execute(
            "SELECT rowid AS rid, dim, vec FROM vectors"
        )
        while True:
            rows = cursor.fetchmany(batch)
            if not rows:
                break
            for row in rows:
                dim = int(row["dim"] or 0)
                blob = row["vec"]
                if not dim or blob is None or len(blob) != dim * 4:
                    continue  # already i8, empty, or an unknown shape
                vector = np.frombuffer(blob, dtype=np.float32)
                pending.append((vecstore.quantize_vector(vector), int(row["rid"])))
            if pending:
                conn.executemany(
                    "UPDATE vectors SET vec = ? WHERE rowid = ?",
                    pending,
                )
                rewritten += len(pending)
                pending.clear()
        conn.commit()
        if rewritten:
            # The freed pages stay inside the file until vacuumed; on the real
            # 1.98 GB index this one-time pass returns about half a gigabyte.
            conn.execute("VACUUM")
    except sqlite3.Error:
        conn.rollback()  # a read-only file keeps its float32 rows; readers cope


def _data_of(row) -> bytes:
    """`file_texts.data`, unsealed when paranoid mode sealed it.

    Sealed rows carry the `AFS1` prefix, so the check costs nothing and both
    layouts answer through the same call sites. Decrypted blobs go through the
    vault- and ciphertext-bound LRU: a warm query that touches the same documents as the last
    one should not pay for their decryption twice."""
    data = row["data"]
    if not vault_mod.Vault.is_sealed(data):
        return data
    vault = vault_mod.current()
    if vault is None:
        raise vault_mod.VaultError(
            "the index is sealed but the vault key is not loaded; "
            "run 'autofind seal status' or restore vault.key"
        )
    cache_key = (vault.cache_identity, hashlib.sha256(data).digest())
    cached = _data_cache_get(cache_key)
    if cached is not None:
        return cached
    plain = vault.open_bytes(data)
    _data_cache_put(cache_key, plain)
    return plain


def _row_slice(row: sqlite3.Row, start: int, end: int, *, admit_blocks: bool = True,
               scan_cache: OrderedDict[bytes, str] | None = None,
               prefix_limit: int | None = None, decoded_length: list[int] | None = None) -> str:
    """`text[start:end]` from a `file_texts` row, inflating only its blocks.

    Rows written before block compression (`block_size = 0`) fall back to
    inflating the whole stream; `_repack_texts` upgrades them on first open.
    The paired prefix_limit/decoded_length arguments are used only for the
    full block-layout hover scan: validate every selected block, but retain
    only a bounded prefix and report the decoded slice length.
    """
    data = _data_of(row)
    block_size = int(row["block_size"] or 0)
    offsets = row["offsets"]
    if not data:
        return ""
    if start < 0:
        start = 0
    if end <= start:
        return ""
    if not block_size or not offsets:
        return _unpack_text(data)[start:end]
    # Plain stdlib array, not numpy: `_row_slice` runs for every snippet, and a
    # one-shot CLI search should not import numpy (70 ms) just to read four
    # block offsets.
    table = array("i")
    table.frombytes(offsets)
    if len(table) < 2:
        return _unpack_text(data)[start:end]
    first = start // block_size
    last = min((end - 1) // block_size, len(table) - 2)
    parts: list[str] = []
    total = 0
    for index in range(first, last + 1):
        lo, hi = int(table[index]), int(table[index + 1])
        compressed = data[lo:hi]
        cache_key = hashlib.sha256(compressed).digest()
        with _DATA_CACHE_LOCK:
            block = _BLOCK_CACHE.get(cache_key)
        if block is None and scan_cache is not None:
            block = scan_cache.get(cache_key)
        if block is None:
            try:
                block = zlib.decompress(compressed).decode("utf-8", "replace")
            except zlib.error:
                return ""
            if admit_blocks:
                with _DATA_CACHE_LOCK:
                    _BLOCK_CACHE[cache_key] = block
                    while len(_BLOCK_CACHE) > _BLOCK_CACHE_MAX_ENTRIES:
                        _BLOCK_CACHE.popitem(last=False)
            elif scan_cache is not None:
                # A tiny scan-local window still reuses nearby duplicate
                # documents, but vanishes with the scan and cannot evict
                # process-wide snippets.
                scan_cache[cache_key] = block
                while len(scan_cache) > _SCAN_BLOCK_CACHE_ENTRIES:
                    scan_cache.popitem(last=False)
        base = index * block_size
        a = max(start - base, 0)
        b = min(end - base, len(block))
        if b > a:
            if prefix_limit is None:
                parts.append(block[a:b])
            else:
                room = prefix_limit - total
                if room > 0:
                    parts.append(block[a:min(b, a + room)])
                total += b - a
    if decoded_length is not None:
        decoded_length.append(total)
    return "".join(parts)


def _row_text(row: sqlite3.Row, *, admit_blocks: bool = True,
              scan_cache: OrderedDict[bytes, str] | None = None) -> str:
    data = _data_of(row)
    if not data:
        return ""
    if not int(row["block_size"] or 0):
        return _unpack_text(data)
    offsets = row["offsets"]
    # Short documents use one stream. When it covers the entire blob, the
    # block slicer would only redo decryption checks and copy the same text.
    length = max(0, int(row["raw_len"] or 0))
    if offsets == struct.pack("=ii", 0, len(data)):
        return _unpack_text(data)[:length]
    return _row_slice(row, 0, length, admit_blocks=admit_blocks, scan_cache=scan_cache)



def _row_text_head(row: sqlite3.Row, limit: int) -> tuple[str, int]:
    """Validate the same blocks as _row_text, retaining only an output prefix.

    Return the actual joined-character count, not the declared raw_len: old or
    malformed rows may contain shorter blocks. A corrupt suffix still makes
    the entire result empty, exactly like the full-document reader.
    """
    data = _data_of(row)
    if not data:
        return "", 0
    block_size = int(row["block_size"] or 0)
    length = max(0, int(row["raw_len"] or 0))
    offsets = row["offsets"]
    if (limit < 0 or block_size <= 0 or not offsets or len(offsets) < 8
            or offsets == struct.pack("=ii", 0, len(data))):
        full = _row_text(row)
        return full[:limit], len(full)
    actual_length: list[int] = []
    prefix = _row_slice(row, 0, length, admit_blocks=False, scan_cache=OrderedDict(),
                        prefix_limit=limit, decoded_length=actual_length)
    return prefix, actual_length[0] if actual_length else 0


def _text_row(conn: sqlite3.Connection, digest: str | None) -> sqlite3.Row | None:
    if not digest:
        return None
    return conn.execute(
        "SELECT hash, raw_len, block_size, offsets, data FROM file_texts WHERE hash = ?",
        (digest,),
    ).fetchone()


def _read_text(conn: sqlite3.Connection, digest: str | None, *, admit_blocks: bool = True,
               scan_cache: OrderedDict[bytes, str] | None = None) -> str:
    row = _text_row(conn, digest)
    return _row_text(row, admit_blocks=admit_blocks, scan_cache=scan_cache) if row else ""


def _iter_chunk_texts(conn: sqlite3.Connection) -> Iterator[tuple[int, str]]:
    """(chunk id, its text) for every chunk, decompressing one file at a time.

    Rows arrive grouped by file, so a document's blob is inflated once and its
    chunks are slices of that one string — the whole reason the text lives per
    file rather than per chunk.
    """
    cursor = conn.execute(
        "SELECT c.id, c.start, c.len, f.text_hash FROM chunks c "
        "JOIN files f ON f.id = c.file_id ORDER BY c.file_id, c.ord"
    )
    current: str | None = None
    text = ""
    admit_blocks = os.environ.get("AUTOFIND_SCAN_LOCAL_BLOCK_CACHE", "0") != "1"
    scan_cache: OrderedDict[bytes, str] | None = None if admit_blocks else OrderedDict()
    for row in cursor:
        digest = row["text_hash"]
        if digest != current:
            current = digest
            # The next decompression may allocate both all decoded blocks and
            # their joined document. Do not retain the previous full string
            # during that allocation; already yielded chunks are independent.
            text = ""
            text = _read_text(conn, digest, admit_blocks=admit_blocks, scan_cache=scan_cache)
        start = int(row["start"])
        yield int(row["id"]), text[start:start + int(row["len"])]


def _fts_sql(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'chunks_fts'"
    ).fetchone()
    return (row[0] or "") if row else None


def _ensure_vocab(conn: sqlite3.Connection) -> None:
    try:
        conn.execute(VOCAB_SQL)
    except sqlite3.Error:
        pass  # no fts5vocab in this build: the typo channel is simply absent


def _ensure_fts(conn: sqlite3.Connection) -> None:
    """Make the single contentless FTS tier exist and be complete.

    A v9 database has one table with postings only: the text it indexes is a
    span into `file_texts`, so an external-content table would have had to read
    a column that no longer exists. Anything older (or half-built) is dropped
    and refilled — that is one pass over the corpus, not a re-extraction.
    """
    if _meta(conn, "sealed") == "1":
        # Paranoid mode: no postings on disk. Content search rides the
        # in-RAM BM25; recreating FTS here would write the whole vocabulary
        # back in plaintext.
        return
    sql = _fts_sql(conn)
    if sql is not None:
        flat = sql.replace(" ", "").lower()
        contentless = "content=''" in flat or 'content=""' in flat
        # A table with a prefix index is a v9 beta: correct but 126 MB bigger
        # than it needs to be, so it is rebuilt once, like any half-built one.
        if contentless and "prefix=" not in flat:
            supports_delete = "contentless_delete=1" in flat
            _set_meta(conn, "fts_delete", "1" if supports_delete else "0")
            _ensure_vocab(conn)
            if _meta(conn, "fts_v9") == "1":
                return
    _rebuild_fts(conn)


def _rebuild_fts(conn: sqlite3.Connection, batch: int = 4000) -> None:
    """Drop and refill `chunks_fts` from the chunk spans."""
    conn.execute("DROP TABLE IF EXISTS chunks_vocab")
    conn.execute("DROP TABLE IF EXISTS chunks_fts")
    try:
        conn.execute(FTS_DELETE_SQL)
        _set_meta(conn, "fts_delete", "1")
    except sqlite3.Error:
        conn.execute(FTS_PLAIN_SQL)
        _set_meta(conn, "fts_delete", "0")
    pending: list[tuple[int, str]] = []
    pending_bytes = 0

    def flush_pending() -> None:
        nonlocal pending_bytes
        conn.executemany("INSERT INTO chunks_fts(rowid, text) VALUES(?,?)", pending)
        pending.clear()
        pending_bytes = 0

    for chunk_id, text in _iter_chunk_texts(conn):
        # CJK runs become bigrams here, in the same index as the latin words:
        # one tier, not the main table plus a full copy of the CJK subset.
        rendered = cjk_bigrams(text)
        size = getsizeof(rendered)
        # Unicode strings can occupy four bytes per character, and bigrams
        # expand CJK text. The established row cap alone can retain tens of
        # MiB. Keep the same transaction, statement order and all rows, with
        # an additional byte ceiling (one oversized row still fits alone).
        if pending and pending_bytes + size > _FTS_REBUILD_BATCH_BYTES:
            flush_pending()
        pending.append((chunk_id, rendered))
        pending_bytes += size
        if len(pending) >= batch:
            flush_pending()
    if pending:
        flush_pending()
    _ensure_vocab(conn)
    _set_meta(conn, "fts_v9", "1")


def _fold_chunk_text(conn: sqlite3.Connection, batch: int = 2000) -> None:
    """v9 step one: move chunk text into one blob per file, keep the spans.

    Chunks overlap, so the text is rebuilt as their newline join and every
    chunk keeps the span it occupies in it. The result is not byte-identical to
    the extracted document (the overlap stays), but it is exact for snippets,
    regex and the FTS rebuild — and it needs no re-extraction of 14 000 files.
    """
    conn.execute("DROP TABLE IF EXISTS chunks_v9")
    conn.execute(
        "CREATE TABLE chunks_v9 (id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, "
        "ord INTEGER NOT NULL, start INTEGER NOT NULL, len INTEGER NOT NULL)"
    )
    cursor = conn.execute(
        "SELECT id, file_id, ord, text FROM chunks ORDER BY file_id, ord"
    )
    chunk_rows: list[tuple[int, int, int, int, int]] = []
    text_rows: dict[bytes, tuple[bytes, int, int, bytes, bytes]] = {}
    hashes: dict[int, bytes] = {}
    file_id: int | None = None
    parts: list[str] = []
    ids: list[int] = []
    ords: list[int] = []

    def flush_file() -> None:
        if file_id is None or not parts:
            return
        text = "\n".join(parts)
        packed = _pack_text(text)
        text_rows[packed[0]] = packed
        hashes[file_id] = packed[0]
        position = 0
        for chunk_id, order, part in zip(ids, ords, parts):
            chunk_rows.append((chunk_id, file_id, order, position, len(part)))
            position += len(part) + 1
        parts.clear()
        ids.clear()
        ords.clear()

    def flush_batch() -> None:
        if chunk_rows:
            conn.executemany(
                "INSERT INTO chunks_v9(id, file_id, ord, start, len) VALUES(?,?,?,?,?)",
                chunk_rows,
            )
            chunk_rows.clear()
        if text_rows:
            conn.executemany(
                "INSERT INTO file_texts(hash, raw_len, block_size, offsets, data) "
                "VALUES(?,?,?,?,?) ON CONFLICT(hash) DO NOTHING",
                list(text_rows.values()),
            )
            text_rows.clear()

    while True:
        rows = cursor.fetchmany(batch)
        if not rows:
            break
        for row in rows:
            if row["file_id"] != file_id:
                flush_file()
                file_id = int(row["file_id"])
            parts.append(row["text"] or "")
            ids.append(int(row["id"]))
            ords.append(int(row["ord"]))
        flush_batch()
    flush_file()
    flush_batch()
    cursor.close()
    conn.execute("DROP TABLE chunks")
    conn.execute("ALTER TABLE chunks_v9 RENAME TO chunks")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks(file_id)")
    conn.executemany(
        "UPDATE files SET text_hash = ? WHERE id = ?",
        [(digest, fid) for fid, digest in hashes.items()],
    )


def _migrate_file_vectors(conn: sqlite3.Connection, batch: int = 20000) -> None:
    """v9 step two: mean-pool the per-chunk vectors into one binary row per file."""
    try:
        pending = conn.execute(
            "SELECT COUNT(*) FROM vectors WHERE owner_type='chunk'"
        ).fetchone()[0]
    except sqlite3.Error:
        return
    if not pending:
        return
    file_of = {int(row[0]): int(row[1]) for row in conn.execute("SELECT id, file_id FROM chunks")}
    sums: dict[int, np.ndarray] = {}
    counts: dict[int, int] = {}
    cursor = conn.execute("SELECT owner_id, dim, vec FROM vectors WHERE owner_type='chunk'")
    while True:
        rows = cursor.fetchmany(batch)
        if not rows:
            break
        for row in rows:
            file_id = file_of.get(int(row["owner_id"]))
            dim = int(row["dim"] or 0)
            if file_id is None or not dim:
                continue
            vector = vecstore.dequantize_vector(row["vec"], dim)
            if file_id in sums:
                sums[file_id] += vector
                counts[file_id] += 1
            else:
                sums[file_id] = vector.copy()
                counts[file_id] = 1
    packed = [
        (file_id, int(vector.shape[0]), filevec.to_bits(vector / counts[file_id]))
        for file_id, vector in sums.items()
    ]
    conn.executemany(
        "INSERT INTO file_vectors(file_id, dim, bits) VALUES(?,?,?) "
        "ON CONFLICT(file_id) DO UPDATE SET dim=excluded.dim, bits=excluded.bits",
        packed,
    )
    conn.execute("DELETE FROM vectors WHERE owner_type='chunk'")


def _repack_texts(conn: sqlite3.Connection) -> None:
    """Upgrade whole-stream `file_texts` rows to block compression.

    Only an index built by the first cut of v9 has such rows; a fresh one is
    written in blocks from the start. The text is unchanged, so the hash (and
    every `files.text_hash`) stays valid.
    """
    try:
        rows = conn.execute(
            "SELECT hash, data FROM file_texts "
            "WHERE block_size = 0 OR offsets IS NULL OR length(offsets) < 8"
        ).fetchall()
    except sqlite3.Error:
        return
    if not rows:
        return
    updates = []
    for row in rows:
        data = row["data"]
        if vault_mod.Vault.is_sealed(data):
            continue  # sealed rows are already block-compressed; repacking plaintext would corrupt them
        text = _unpack_text(data)
        if not text:
            continue
        _, raw_len, block_size, offsets, packed = _pack_text(text)
        updates.append((raw_len, block_size, offsets, packed, row["hash"]))
    conn.executemany(
        "UPDATE file_texts SET raw_len=?, block_size=?, offsets=?, data=? WHERE hash=?",
        updates,
    )
    conn.commit()


def _migrate_v10(conn: sqlite3.Connection) -> None:
    """Schema v10: finish content-addressing the shared texts.

    v9 already stores a document's text once per content hash; what was
    missing was the bookkeeping around it. Two one-time steps:

    * the refcount index on `files.text_hash` (the column arrives with the
      v9 migration, so the index belongs here, not in SCHEMA), so dropping
      a file can ask "who else still holds this text?" in one seek instead
      of a scan;
    * a sweep of orphaned `file_texts` rows — texts no file references
      anymore, left behind by deletes from before the refcount check
      existed. They were invisible in every count but still on disk.
    """
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_text_hash ON files(text_hash)")
    try:
        removed = conn.execute(
            "DELETE FROM file_texts WHERE hash NOT IN "
            "(SELECT text_hash FROM files WHERE text_hash IS NOT NULL)"
        ).rowcount
    except sqlite3.Error:
        removed = 0
    if removed and removed > 0:
        # The freed pages only leave the file on a VACUUM; this runs once.
        try:
            conn.commit()
            conn.execute("VACUUM")
        except sqlite3.Error:
            pass


def _migrate_v9(conn: sqlite3.Connection) -> None:
    """Schema v9: text once per file, chunks as spans, one FTS, binary vectors.

    Everything here is derived from what the old database already holds, so an
    existing index upgrades in one pass — no file is read from disk again.
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(chunks)")}
    if "text" in columns:
        _fold_chunk_text(conn)
    for table in ("chunks_cjk", "chunks_tri", "chunks_vocab", "chunks_fts"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    conn.execute("DELETE FROM meta WHERE key IN ('trigram', 'aux_fts_backfill', 'fts_v9')")
    _migrate_file_vectors(conn)
    conn.commit()


def _migrate_v12(conn: sqlite3.Connection) -> None:
    """Schema v12: the directory prefixes move to their own table, the file
    row keeps only the basename, and every content hash becomes a 32-byte
    BLOB instead of a 64-character hex string.

    The measured shape on the 100k corpus: 100k files shared 100 directory
    prefixes, and the path column plus its UNIQUE autoindex cost ~25 MB of
    duplicated text. `files` becomes a view with INSTEAD OF triggers, so the
    read/write surface every caller uses stays exactly the same.
    """
    conn.execute("PRAGMA foreign_keys=OFF")
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='dirs'").fetchone():
        conn.execute(
            "CREATE TABLE dirs (dir_id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE)"
        )
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='file_rows'").fetchone():
        conn.execute(
            "CREATE TABLE file_rows ("
            "id INTEGER PRIMARY KEY, dir_id INTEGER NOT NULL REFERENCES dirs(dir_id), "
            "name TEXT NOT NULL, char_mask INTEGER, size INTEGER NOT NULL, mtime REAL NOT NULL, "
            "sha256 BLOB NOT NULL, kind TEXT NOT NULL, doc_date TEXT, indexed_at REAL NOT NULL, "
            "text_hash BLOB, UNIQUE(dir_id, name))"
        )
    legacy = conn.execute(
        "SELECT type FROM sqlite_master WHERE name = 'files'"
    ).fetchone()
    if legacy is not None and legacy[0] == "table":
        # A path splits into directory + basename exactly: the row already
        # carries `name`, so the prefix is pure arithmetic - no separator
        # escaping, no instr-first-vs-last traps.
        conn.execute(
            "INSERT OR IGNORE INTO dirs(path) "
            "SELECT DISTINCT substr(path, 1, length(path) - length(name) - 1) "
            "FROM files WHERE name IS NOT NULL"
        )
        conn.execute(
            "INSERT OR IGNORE INTO file_rows(id, dir_id, name, char_mask, size, mtime, "
            "sha256, kind, doc_date, indexed_at, text_hash) "
            "SELECT f.id, d.dir_id, f.name, f.char_mask, f.size, f.mtime, "
            "unhex(f.sha256), f.kind, f.doc_date, f.indexed_at, unhex(f.text_hash) "
            "FROM files f JOIN dirs d ON d.path = substr(f.path, 1, length(f.path) - length(f.name) - 1)"
        )
        conn.execute("DROP TABLE files")
        # The text store: same rows, the key becomes the 32 raw bytes.
        conn.execute("ALTER TABLE file_texts RENAME TO file_texts_v11")
        conn.execute(
            "CREATE TABLE file_texts ("
            "hash BLOB PRIMARY KEY, raw_len INTEGER NOT NULL, "
            "block_size INTEGER NOT NULL DEFAULT 0, offsets BLOB NOT NULL DEFAULT x'', "
            "data BLOB NOT NULL)"
        )
        conn.execute(
            "INSERT INTO file_texts SELECT unhex(hash), raw_len, block_size, offsets, data "
            "FROM file_texts_v11"
        )
        conn.execute("DROP TABLE file_texts_v11")
        conn.execute(
            "UPDATE images SET sha256 = unhex(sha256) "
            "WHERE sha256 IS NOT NULL AND typeof(sha256) = 'text'"
        )
        # The child tables carry `REFERENCES files(id)`, and a view cannot
        # back a foreign key: each one is recreated against file_rows, rows
        # copied verbatim.
        for table, columns, target in (
            ("chunks", "id, file_id, ord, start, len", "chunks_v12"),
            ("file_vectors", "file_id, dim, bits", "file_vectors_v12"),
            ("images", "id, path, file_id, sha256, width, height, size, mtime, thumb, "
             "ocr_text, ocr_boxes, ocr_engine, phash, indexed_at", "images_v12"),
            ("usage", "file_id, opens, last_open", "usage_v12"),
            ("pins", "file_id, added_at", "pins_v12"),
            ("tags", "file_id, tag, added_at", "tags_v12"),
            ("collection_files", "collection_id, file_id, added_at", "collection_files_v12"),
            ("symbols", "id, file_id, name, lowered, kind, line, text", "symbols_v12"),
        ):
            ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            ).fetchone()
            if ddl is None:
                continue
            create = ddl[0].replace("REFERENCES files(id)", "REFERENCES file_rows(id)")
            conn.execute(f"ALTER TABLE {table} RENAME TO {target}")
            conn.execute(create)
            conn.execute(f"INSERT OR IGNORE INTO {table} SELECT {columns} FROM {target}")
            conn.execute(f"DROP TABLE {target}")
    if legacy is not None and legacy[0] == "table":
        # Preserve the existing legacy upgrade behavior. New v12 layouts use
        # the partial index already declared by SCHEMA, without a migration.
        conn.execute("DROP INDEX IF EXISTS idx_files_text_hash")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_files_text_hash ON file_rows(text_hash)")
    else:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_files_text_hash ON file_rows(text_hash) WHERE text_hash IS NOT NULL")
    # The v10 orphan sweep is part of this upgrade too: a database can sit at
    # v11 with sweep work still owed, and the hash conversion must not carry
    # unreferenced texts across.
    conn.execute(
        "DELETE FROM file_texts WHERE hash NOT IN "
        "(SELECT text_hash FROM file_rows WHERE text_hash IS NOT NULL)"
    )
    conn.execute("DROP INDEX IF EXISTS idx_files_mtime")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_mtime ON file_rows(mtime)")
    conn.execute("DROP INDEX IF EXISTS idx_files_size")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_size ON file_rows(size)")
    conn.commit()
    conn.executescript(VIEW_SCHEMA)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()
    conn.execute("PRAGMA foreign_keys=ON")


def _migrate_v11(conn: sqlite3.Connection) -> None:
    """Schema v11: the personal-layer tables (notes, tag_colors) are additive
    and arrive with executescript(SCHEMA); the migration re-runs the v10
    orphan sweep because it is idempotent and a database can sit at v10 with
    sweep work still owed (an interrupted upgrade)."""
    _migrate_v10(conn)


_DOC_DATE_UNKNOWN = object()


class FileWriteTransactionLost(RuntimeError):
    """SQLite aborted the containing batch; continuing would lose earlier rows."""


class Store:
    @staticmethod
    def _close_on_failed_open(method):
        """A constructor that rejects an index must not leak its connection.

        `doctor` and the embedder guard deliberately open a reader that can be
        refused (wrong embedder, damaged schema). Before this guard the refused
        connection stayed alive until GC, which on Windows also kept the file
        locked for the caller's temporary directory.
        """
        @wraps(method)
        def guarded(self, *args, **kwargs):
            try:
                method(self, *args, **kwargs)
            except BaseException:
                conn = getattr(self, "conn", None)
                if conn is not None:
                    conn.close()
                raise
        return guarded

    @_close_on_failed_open
    def __init__(
        self,
        path: str | Path,
        embedder: str = "hashing-384",
        dim: int = 384,
        readonly: bool = False,
        cache: VectorCache | None = None,
        vector_backend: str = "pack",
        ram_bm25: bool | None = None,
        cache_kb: int | None = None,
    ) -> None:
        self.path = Path(path)
        self.readonly = readonly
        self.cache = cache
        self._ram_bm25 = _RAM_BM25_ENABLED if ram_bm25 is None else bool(ram_bm25)
        self._requested_backend = vector_backend
        if readonly:
            uri = f"file:{quote(self.path.as_posix(), safe='/')}?mode=ro"
            # Read Stores are shared by concurrent search channels. CPython's
            # prepared-statement cache can mix bound parameters/rows or raise
            # InterfaceError when two threads execute the same cached statement.
            # SQLite itself serializes the uncached statements safely. Keep the
            # separate writer's statement cache for indexing throughput.
            self.conn = sqlite3.connect(uri, uri=True, check_same_thread=False, cached_statements=0)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        # Do this before schema setup/migrations; a future database must not
        # be opened and silently stamped with this older schema version.
        if self._schema_version() > SCHEMA_VERSION:
            raise ValueError("index was made by a newer AutoFind; update this app first")
        self._packed_file_identity = packed_content.identity(self.path)
        self._generation_identity = store_generation.file_identity(self.path)
        # Fuzzy and lexical channels can share this SQLite connection. Never
        # execute the same prepared clock statement concurrently.
        self._generation_lock = threading.Lock()
        self._generation_version = None
        self._generation_batch_started = False
        self.conn.row_factory = sqlite3.Row
        self.conn.create_function("regexp", 2, _regexp, deterministic=True)
        # SQLite lower() is ASCII-only; match Unicode query normalization.
        self.conn.create_function("af_tag_lower", 1, str.lower, deterministic=True)
        self._vec_key: tuple | None = None
        self._typo_lock = threading.Lock()
        self._typo_corrections: OrderedDict[str, str | None] = OrderedDict()
        self._typo_stamp: tuple | None = None
        self._regex_texts: list[tuple[int, str]] = []
        self._regex_text_version: int | None = None
        self._regex_text_bytes = 0
        self._regex_text_complete = False
        self._vec_gen = 0  # bumped by `_invalidate_vectors`, part of that key
        # The indexer's decide phase already proved these paths absent from the
        # table. A writer can then skip the "did this file exist?" queries and
        # the old-chunks cleanup for them — ~5 SQL round-trips per file on a
        # fresh index, which measured as the largest single wall cost.
        self._new_paths: set[str] = set()
        self._raw_new_path = os.environ.get("AUTOFIND_RAW_NEW_PATH", "0") == "1"
        self._retain_verified_blob = os.environ.get("AUTOFIND_RETAIN_VERIFIED_BLOB", "0") == "1"
        self._batch_content_revision = os.environ.get("AUTOFIND_BATCH_CONTENT_REVISION", "0") == "1"
        self._content_revision_dirty = False
        self._pending_fts_rows: list[tuple[int, str | tuple[str, int, int]]] = []
        self._file_key: tuple[int, int] | None = None
        self._response_cache_nonce: str | None = None
        self._read_cache_nonce = object()
        self._checkout = None  # the pack this Store currently holds from PACKS
        self.dim = dim
        self._fts_delete = True  # contentless FTS supports DELETE FROM
        self._sealed: bool | None = None
        vecstore.PACKS.ref(self.path)
        self._vec_backend = "filebin"
        self._image_vec_backend = "blob"
        # Read-heavy tuning, measured against the forums' standard set: mmap
        # lets SQLite read pages without a read() syscall (the FTS index and
        # vector blobs are exactly such cold reads), and a real page cache
        # keeps the hot vocabulary resident. busy_timeout softens the watcher
        # racing a manual index run for the write lock.
        self.conn.execute("PRAGMA mmap_size=0" if readonly else "PRAGMA mmap_size=1073741824")
        # A read-only connection keeps its pages in the OS page cache anyway
        # (the mmap above), so a private 32 MB cache is 24 MB of duplicated
        # RSS per open Store. Writers keep the bigger cache: indexing is the
        # workload where the hot vocabulary actually pays.
        # The indexer's write store wants the big hot-vocabulary cache; the
        # server's write store only ever saves recent searches and pins, so
        # the caller may ask for a smaller one.
        # Five server readers plus the write Store made the private page cache
        # ~14 MB before a single file was searched. The OS page cache already
        # backs the mmap, so 512 KiB per reader is enough for hot metadata.
        default_cache = -512 if readonly else -32000
        self.conn.execute(f"PRAGMA cache_size={cache_kb or default_cache}")
        self.conn.execute("PRAGMA busy_timeout=5000")
        if not readonly:
            self.conn.execute("PRAGMA journal_mode=WAL")
            # A rebuild is a disposable index: fsync per commit buys nothing
            # when the corpus is being generated. The shipped default keeps
            # NORMAL so a crash cannot corrupt the user's index.
            sync = "OFF" if os.environ.get("AUTOFIND_FAST_INDEX") == "1" else "NORMAL"
            self.conn.execute(f"PRAGMA synchronous={sync}")
            if sync == "OFF":
                self.conn.execute("PRAGMA temp_store=MEMORY")
                self.conn.execute("PRAGMA wal_autocheckpoint=0")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.executescript(SCHEMA)
            self._migrate()
            # Relocation probes only real digests. Omit empty name-only keys in
            # fresh indexes; IF NOT EXISTS leaves existing full indexes intact.
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_files_sha256 ON file_rows(sha256) "
                              "WHERE length(sha256) > 0")
            self._check_embedder(embedder, dim)
            self._vec_backend = self._setup_vectors(dim, writable=True)
            file_vector_store.install_revision_tracking(self.conn)
            self._generation_version = store_generation.install(self.conn)
        else:
            if self._schema_version() < SCHEMA_VERSION:
                # A reader that opens an index built by an older version still has
                # to migrate it, otherwise every `usage` or `char_mask` query fails.
                # It costs one short writable connection, once, after an upgrade.
                self._migrate_externally()
            # Readers used to skip this check: a query embedder from another
            # model silently produced vectors in the wrong space.
            self._check_embedder(embedder, dim)
            self._vec_backend = self._setup_vectors(dim, writable=False)
        self._sealed = self._meta_flag("sealed", False)
        self._fts_delete = self._meta_flag("fts_delete", True)
        self._commit_transaction()

    def _meta_flag(self, key: str, default: bool) -> bool:
        value = _meta(self.conn, key)
        if value is None:
            return default
        return value == "1"

    def _setup_vectors(self, dim: int, writable: bool) -> str:
        """Documents always use `filebin` since v9.

        One binary vector per file needs no index and no side file: 14 000 rows
        is a 5 MB matvec, which beats any structure that has to be built,
        versioned and remapped. `--vector-backend sqlite-vec` additionally
        attaches vec0 and mirrors the chunk/image vectors; it never changes the
        document search path, which stays file-level.
        """
        requested = str(self._requested_backend).strip().lower().replace("_", "-")
        if requested == "sqlite-vec":
            try:
                self._image_vec_backend = prepare_vectors(self.conn, dim, writable)
            except RuntimeError:
                # An index written with vec0 but an extension-less process can
                # still read the authoritative blobs; degrade, do not fail open.
                self._image_vec_backend = "blob"
        return "filebin"

    # ---------------------------------------------------------------- schema

    @property
    def has_trigram(self) -> bool:
        """Kept for callers: the 3-gram tier is gone (it cost 778 MB here).

        The typo channel now reads the FTS vocabulary instead of a second copy
        of the corpus, so there is no table to check.
        """
        return False

    def _schema_version(self) -> int:
        try:
            return int(self.conn.execute("PRAGMA user_version").fetchone()[0])
        except sqlite3.Error:
            return 0

    def _migrate_externally(self) -> None:
        upgrade_readonly_database(self.path, SCHEMA, _migrate_connection)

    def _migrate(self) -> None:
        _migrate_connection(self.conn)

    def _check_embedder(self, embedder: str, dim: int) -> None:
        stored = self.get_meta("embedder")
        if stored is None:
            if self.readonly:
                return  # an old index has no marker; a reader must not write one
            self.set_meta("embedder", embedder)
            self.set_meta("dim", str(dim))
        elif stored != embedder:
            raise RuntimeError(
                f"index built with embedder '{stored}', current is '{embedder}'. "
                "Reindex into a fresh database or pass --db."
            )

    def self_test(self) -> dict:
        """Integrity check: counts, orphans, sealed state."""
        report: dict[str, Any] = {"ok": True, "issues": []}
        try:
            for name, sql in (
                ("files", "SELECT COUNT(*) FROM files"),
                ("chunks", "SELECT COUNT(*) FROM chunks"),
                ("texts", "SELECT COUNT(*) FROM file_texts"),
                ("images", "SELECT COUNT(*) FROM images"),
            ):
                report[name] = int(self.conn.execute(sql).fetchone()[0])
            orphans = self.conn.execute(
                "SELECT COUNT(*) FROM chunks c WHERE NOT EXISTS "
                "(SELECT 1 FROM files f WHERE f.id = c.file_id)"
            ).fetchone()[0]
            if orphans:
                report["issues"].append(f"{orphans} orphan chunks")
            orphan_imgs = self.conn.execute(
                "SELECT COUNT(*) FROM images i WHERE NOT EXISTS "
                "(SELECT 1 FROM files f WHERE f.id = i.file_id)"
            ).fetchone()[0]
            if orphan_imgs:
                report["issues"].append(f"{orphan_imgs} orphan images")
            empty = self.conn.execute(
                "SELECT COUNT(*) FROM file_texts WHERE data IS NULL OR data = ''"
            ).fetchone()[0]
            if empty:
                report["issues"].append(f"{empty} empty text rows")
            report["ok"] = len(report["issues"]) == 0
        except Exception as exc:
            report["ok"] = False
            report["issues"].append(str(exc))
        return report

    @property
    def sealed(self) -> bool:
        """Paranoid mode: content blobs are sealed at rest."""
        cached = self._sealed
        if not self.readonly and cached is not None:
            return cached
        try:
            cached = self._meta_flag("sealed", False)
            if not self.readonly:
                self._sealed = cached
            return cached
        except Exception:
            return False

    def save_search_query(self, q: str) -> None:
        """Store a search query in the recent searches table (max 10)."""
        personal_store.save_search_query(self.conn, q)

    def get_meta(self, key: str) -> str | None:
        if key == "bm25_content_revision":
            return self._content_revision()
        return _get_meta(self.conn, key)

    def set_meta(self, key: str, value: str) -> None:
        _set_meta(self.conn, key, value)
        if key == "sealed":
            self._sealed = value == "1"

    # ----------------------------------------------------------------- files

    def get_file(self, path: str) -> sqlite3.Row | None:
        # The indexed form: dirs lookup by unique path, then the thin
        # (dir_id, name) index - a view filter on the computed path column
        # would concatenate all 100k rows first.
        dirpath, name = _split_path(path)
        return self.conn.execute(
            "SELECT r.id AS id, d.path || '\\' || r.name AS path, r.name AS name, "
            "r.char_mask AS char_mask, r.size AS size, r.mtime AS mtime, "
            "r.sha256 AS sha256, r.kind AS kind, r.doc_date AS doc_date, "
            "r.indexed_at AS indexed_at, r.text_hash AS text_hash "
            "FROM file_rows r JOIN dirs d ON d.dir_id = r.dir_id "
            "WHERE d.path = ? AND r.name = ?",
            (dirpath, name),
        ).fetchone()

    def file_by_id(self, file_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()

    def file_stats_batch(self, paths: Sequence[str], *, include_image_payload: bool = False) -> list[sqlite3.Row]:
        """Return scanner metadata, optionally with same-snapshot own-image evidence."""
        if not paths:
            return []
        wanted = [(position, *_split_path(path)) for position, path in enumerate(paths)]
        values = ",".join(["(?,?,?)"] * len(wanted))
        image_payload = (
            ", CASE WHEN r.kind='image' THEN (SELECT i.sha256=r.sha256 FROM images i "
            "WHERE i.file_id=r.id LIMIT 1) ELSE 0 END AS own_image_payload"
            if include_image_payload else ""
        )
        return self.conn.execute(
            f"WITH wanted(position, directory, name) AS (VALUES {values}) "
            f"SELECT r.size, r.mtime, r.sha256{image_payload} FROM wanted "
            "LEFT JOIN dirs d ON d.path = wanted.directory "
            "LEFT JOIN file_rows r ON r.dir_id = d.dir_id AND r.name = wanted.name "
            "ORDER BY wanted.position",
            tuple(value for item in wanted for value in item),
        ).fetchall()

    def mark_new(self, path: str) -> None:
        """Remember a path the caller proved absent, enabling the insert fast
        path used by a first-time index run."""
        self._new_paths.add(str(path) if self._raw_new_path else os.path.normcase(str(path)))

    def is_new(self, path: str) -> bool:
        return (str(path) if self._raw_new_path else os.path.normcase(str(path))) in self._new_paths

    def end_new(self, path: str) -> None:
        self._new_paths.discard(str(path) if self._raw_new_path else os.path.normcase(str(path)))

    def _begin_write(self) -> None:
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")
            self._generation_batch_started = (
                getattr(self, "_generation_version", None) == 2 and store_generation.begin_batch(self.conn)
            )

    @contextmanager
    def file_savepoint(self) -> Iterator[None]:
        """Roll back just one failed file without committing earlier batch rows."""
        self._begin_write()
        # A flush can rebind the pending FTS list while the savepoint is open.
        # Its prior rows are undone by SQLite rollback, so restore the original
        # buffer and trim rows from the failed file. No per-file list copy.
        pending = self._pending_fts_rows
        pending_count = len(pending)
        revision_dirty = self._content_revision_dirty
        self.conn.execute("SAVEPOINT autofind_file_write")
        try:
            yield
            self.conn.execute("RELEASE autofind_file_write")
        except BaseException:
            try:
                self.conn.execute("ROLLBACK TO autofind_file_write")
                self.conn.execute("RELEASE autofind_file_write")
            except sqlite3.Error as rollback_error:
                # SQLITE_FULL/ROLLBACK may have already aborted the entire
                # batch. Do not silently continue and claim prior rows saved.
                self.rollback()
                raise FileWriteTransactionLost("SQLite lost the indexing batch") from rollback_error
            del pending[pending_count:]
            self._pending_fts_rows = pending
            # A Store read can flush an earlier file's pending revision inside
            # this savepoint. SQLite rolled that write back; keep the obligation
            # to publish the surviving transaction's revision on commit.
            self._content_revision_dirty |= revision_dirty
            self._invalidate_vectors()
            raise

    def _dir_id_for_path(self, dirpath: str) -> int:
        # A dirs row id can be deleted/reused by another writer. Resolve the
        # path while holding this transaction's write lock; a process-local
        # id cache (even checked by data_version before BEGIN) cannot prove
        # the id still denotes this directory.
        self._begin_write()
        found = self.conn.execute(
            "SELECT dir_id FROM dirs WHERE path = ?", (dirpath,),
        ).fetchone()
        if found is None:
            self.conn.execute("INSERT INTO dirs(path) VALUES(?)", (dirpath,))
            found = self.conn.execute("SELECT dir_id FROM dirs WHERE path = ?", (dirpath,)).fetchone()
        return int(found[0])

    def upsert_file(
        self, path: str, size: int, mtime: float, sha256: str, kind: str,
        doc_date: str | None = None,
    ) -> int:
        # Writes go straight to dirs+file_rows: SQLite refuses an UPSERT
        # against the `files` view, and this is the one writer that needs it.
        dirpath, name = _split_path(path)
        dir_id = self._dir_id_for_path(dirpath)
        values = (
            dir_id, name, char_mask(name), size, mtime, sha256, kind, doc_date, time.time()
        )
        if self.is_new(path):
            # Plain INSERT: there is no old row to update, and last_insert_rowid
            # gives us the id without a second SELECT. The caller clears the
            # marker after the whole file has been stored.
            cursor = self.conn.execute(
                "INSERT INTO file_rows(dir_id, name, char_mask, size, mtime, sha256, "
                "kind, doc_date, indexed_at) VALUES(?,?,?,?,?,?,?,?,?)",
                values,
            )
            return int(cursor.lastrowid or 0)
        sql = (
            "INSERT INTO file_rows(dir_id, name, char_mask, size, mtime, sha256, kind, doc_date, indexed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(dir_id, name) DO UPDATE SET char_mask=excluded.char_mask, "
            "size=excluded.size, mtime=excluded.mtime, sha256=excluded.sha256, "
            "kind=excluded.kind, doc_date=COALESCE(excluded.doc_date, doc_date), "
            "indexed_at=excluded.indexed_at"
        )
        if sqlite3.sqlite_version_info >= (3, 35, 0):
            return int(self.conn.execute(sql + " RETURNING id", values).fetchone()[0])
        self.conn.execute(sql, values)
        row = self.conn.execute(
            "SELECT id FROM file_rows WHERE dir_id = ? AND name = ?", (dir_id, name)
        ).fetchone()
        return int(row["id"])

    def upsert_prepared_file(
        self, path: str, size: int, mtime: float, sha256, kind: str,
        doc_date: str | None = None, *, expect_new: bool = False,
        prepared_reference: tuple[bytes, int, bytes | None] | None = None,
    ) -> tuple[int, bool]:
        """Return the persisted ID and whether this transaction inserted it.

        The scan's absence hint is not authoritative. Under the writer lock,
        use a conflict-safe insert, falling back to an update when another
        writer has since created the path. Only an actual insert may skip
        clearing old chunks/metadata in the prepared persistence adapter.
        A prepared reference is installed only on a successful insert; the
        caller must persist matching packed content in the same file savepoint.
        """
        if not expect_new:
            return self.upsert_file(path, size, mtime, sha256, kind, doc_date), False
        dirpath, name = _split_path(path)
        dir_id = self._dir_id_for_path(dirpath)
        cursor = self.conn.execute(
            "INSERT INTO file_rows(dir_id, name, char_mask, size, mtime, sha256, kind, doc_date, indexed_at, "
            "text_hash, doc_date_checked_year, doc_date_checked_hash) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(dir_id, name) DO NOTHING",
            (dir_id, name, char_mask(name), size, mtime, sha256, kind, doc_date, time.time(),
             *(prepared_reference or (None, 0, None))),
        )
        if cursor.rowcount == 1:
            return int(cursor.lastrowid or 0), True
        self.end_new(path)
        return self.upsert_file(path, size, mtime, sha256, kind, doc_date), False

    def refresh_indexed_metadata(
        self, file_id: int, size: int, mtime: float, kind: str, sha256,
    ) -> None:
        """Touch only metadata of a same-digest row verified under the write lock."""
        self._begin_write()
        self.conn.execute(
            "UPDATE file_rows SET size=?, mtime=?, kind=?, indexed_at=? WHERE id=?",
            (size, mtime, kind, time.time(), int(file_id)),
        )
        if kind == "image":
            # A canonical image twin relies on these stamps agreeing with the
            # same digest in file_rows. Do not retain obsolete image metadata.
            self.conn.execute(
                "UPDATE images SET size=?, mtime=? WHERE file_id=? AND sha256=? "
                "AND (size<>? OR mtime<>?)",
                (size, mtime, int(file_id), sha256, size, mtime),
            )

    def refresh_nonimage_if_digest(
        self, path: str, size: int, mtime: float, kind: str, sha256: bytes,
    ) -> bool:
        """Atomically prove the prepared digest and refresh non-image metadata."""
        if kind == "image" or not isinstance(sha256, bytes) or len(sha256) != 32:
            return False
        self._begin_write()
        directory, name = _split_path(path)
        # Match the same indexed directory/name identity as get_file. A
        # missing or changed row is untouched and the worker must retry.
        cursor = self.conn.execute(
            "UPDATE file_rows SET size=?,mtime=?,kind=?,indexed_at=? "
            "WHERE dir_id=(SELECT dir_id FROM dirs WHERE path=?) AND name=? AND sha256=?",
            (size, mtime, kind, time.time(), directory, name, sha256),
        )
        # SQLite's optional count_changes pragma returns one result row;
        # finish it before consulting rowcount. Normal Store connections
        # have no result set and retain the single-statement fast path.
        if cursor.description is not None:
            cursor.fetchall()
        return cursor.rowcount == 1

    def relocate_stale(self, sha256: str, new_path: str) -> int | None:
        """Move a stale row with the same bytes to ``new_path``, keeping its id.

        A rename is a path change with identical content whose old path no
        longer exists. Reusing the row keeps notes, tags, pins, usage and
        vectors attached to the file; inserting a fresh row would silently
        drop all of them. An identical file that is still on disk is a copy,
        not a rename, and is left alone.
        """
        if not sha256 or not new_path:
            return None
        self._begin_write()
        def eligible(row: sqlite3.Row) -> bool:
            old_path = str(row["path"] or "")
            return bool(old_path and old_path != new_path and not Path(old_path).exists())

        cursor = self.conn.execute("SELECT id, path FROM files WHERE sha256 = ? AND length(sha256) > 0", (sha256,))
        try:
            if os.environ.get("AUTOFIND_STREAM_RELOCATION_ROWS", "0") == "1":
                selected = None
                for row in cursor:
                    # Keep scanning metadata to preserve late SQLite errors;
                    # once a source is chosen no further filesystem probes
                    # are needed, exactly as with the old fetched row list.
                    if selected is None and eligible(row):
                        selected = row
            else:
                selected = next((row for row in cursor.fetchall() if eligible(row)), None)
        finally:
            cursor.close()
        if selected is None:
            return None
        if self.get_file(new_path) is not None:
            return None  # preserve an already-indexed destination's own ID
        dirpath, name = _split_path(new_path)
        dir_id = self._dir_id_for_path(dirpath)
        self.conn.execute(
            "UPDATE file_rows SET dir_id = ?, name = ?, char_mask = ? WHERE id = ?",
            (dir_id, name, char_mask(name), int(selected["id"])),
        )
        self.conn.execute(
            "UPDATE images SET path = ? WHERE file_id = ?", (new_path, int(selected["id"]))
        )
        _set_meta(self.conn, "name_path_revision", str(int(_meta(self.conn, "name_path_revision") or 0) + 1))
        self.end_new(new_path)
        return int(selected["id"])

    def doc_dates(self, file_ids: Iterable[int]) -> dict[int, str]:
        """The document-claimed date per file id, when the index knows one."""
        ids = [int(fid) for fid in file_ids]
        if not ids:
            return {}
        try:
            variable_limit = self.conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
        except (AttributeError, sqlite3.Error):
            variable_limit = 999
        out: dict[int, str] = {}
        # The previous one-shot IN exceeded SQLite's variable budget on a
        # broad enough valid candidate pool. Keep the single statement when
        # it fits, otherwise use exact bounded canonical lookups.
        batch_size = max(1, variable_limit)
        if len(ids) > batch_size:
            ids = sorted(set(ids))
        for start in range(0, len(ids), batch_size):
            batch = ids[start:start + batch_size]
            marks = ",".join("?" * len(batch))
            cursor = self.conn.cursor()
            cursor.row_factory = None
            out.update((int(fid), str(value)) for fid, value in cursor.execute(
                f"SELECT id, doc_date FROM files WHERE id IN ({marks}) AND doc_date IS NOT NULL",
                batch,
            ))
        return out

    def pending_doc_date_rows(self, limit: int = 3000, after_id: int = 0):
        """Only rows whose content/year has not been successfully examined."""
        return self.conn.execute(
            "SELECT id,text_hash FROM file_rows WHERE id>? AND doc_date IS NULL "
            "AND text_hash IS NOT NULL AND (doc_date_checked_year<>? OR doc_date_checked_hash IS NOT text_hash) "
            "ORDER BY id LIMIT ?", (int(after_id), date.today().year, int(limit)),
        ).fetchall()

    def files_without_doc_date(self, limit: int = 3000) -> list[int]:
        return [int(row["id"]) for row in self.pending_doc_date_rows(limit)]

    def set_doc_date(self, file_id: int, doc_date: str | None) -> None:
        # An explicit metadata assignment does not prove a negative probe.
        # Avoid the files view's wide UPDATE trigger and no-op assignments.
        self.conn.execute(
            "UPDATE file_rows SET doc_date=?,doc_date_checked_year=0,doc_date_checked_hash=NULL "
            "WHERE id=? AND (doc_date IS NOT ? OR doc_date_checked_year<>0 OR doc_date_checked_hash IS NOT NULL)",
            (doc_date, int(file_id), doc_date),
        )

    def record_doc_date_probe(self, file_id: int, text_hash, doc_date: str | None) -> bool:
        """Stamp a successful probe of exactly this file content and year."""
        result = self.conn.execute(
            "UPDATE file_rows SET doc_date=?,doc_date_checked_year=?,doc_date_checked_hash=? "
            "WHERE id=? AND text_hash=? AND doc_date IS NULL",
            (doc_date, date.today().year if doc_date is None else 0,
             text_hash if doc_date is None else None, int(file_id), text_hash),
        )
        return result.rowcount == 1

    def _set_text_reference(self, file_id: int, digest, doc_date) -> None:
        # Merge date and receipt into the already-required content reference
        # write. Generic callers that did not examine a date reset the receipt.
        if doc_date is _DOC_DATE_UNKNOWN:
            self.conn.execute(
                "UPDATE file_rows SET text_hash=?,doc_date_checked_year=0,doc_date_checked_hash=NULL WHERE id=?",
                (digest, int(file_id)),
            )
        else:
            self.conn.execute(
                "UPDATE file_rows SET text_hash=?,doc_date=?,doc_date_checked_year=?,doc_date_checked_hash=? WHERE id=?",
                (digest, doc_date, date.today().year if doc_date is None and digest is not None else 0,
                 digest if doc_date is None else None, int(file_id)),
            )

    def chunk_heads(self, file_id: int, limit: int = 3) -> str:
        """The first chunks' text: a document's date lives in its header."""
        rows = self.conn.execute(
            "SELECT c.start, c.len, f.text_hash FROM chunks c "
            "JOIN files f ON f.id = c.file_id WHERE c.file_id = ? ORDER BY c.ord LIMIT ?",
            (int(file_id), limit),
        ).fetchall()
        if not rows:
            return ""
        if os.environ.get("AUTOFIND_HEADER_SLICE", "0").strip().lower() in {"1", "true", "yes", "on"}:
            stored = _text_row(self.conn, rows[0]["text_hash"])
            spans = [(int(row["start"]), int(row["start"]) + int(row["len"])) for row in rows]
            if stored is not None and all(0 <= start <= end for start, end in spans):
                # Preserve the exact existing concatenation, including overlap
                # and newlines. Inflate only blocks intersecting these spans.
                first = min(start for start, _ in spans)
                last = max(end for _, end in spans)
                text = _row_slice(stored, first, last)
                return "\n".join(text[start - first:end - first] for start, end in spans)
        text = self.text_of(rows[0]["text_hash"])
        return "\n".join(
            text[int(row["start"]):int(row["start"]) + int(row["len"])] for row in rows
        )

    # ------------------------------------------------------------------ text

    def text_of(self, text_hash: str | None) -> str:
        """The stored document text behind a `files.text_hash`, or ""."""
        return _read_text(self.conn, text_hash)

    def text_rows(self, hashes: Iterable[str | None]) -> dict[str, sqlite3.Row]:
        """The `file_texts` rows for several hashes, in as few queries as fit."""
        wanted = [h for h in hashes if h]
        if not wanted:
            return {}
        out: dict[str, sqlite3.Row] = {}
        for start in range(0, len(wanted), 200):
            block = wanted[start:start + 200]
            rows = self.conn.execute(
                "SELECT hash, raw_len, block_size, offsets, data FROM file_texts "
                f"WHERE hash IN ({','.join('?' * len(block))})",
                block,
            ).fetchall()
            for row in rows:
                out[row["hash"]] = row
        return out

    def texts_of(self, hashes: Iterable[str | None]) -> dict[str, str]:
        """Inflate several stored texts in one query, keyed by hash."""
        return {digest: _row_text(row) for digest, row in self.text_rows(hashes).items()}

    def file_text(self, file_id: int) -> str:
        row = self.conn.execute(
            "SELECT text_hash FROM files WHERE id = ?", (int(file_id),)
        ).fetchone()
        return self.text_of(row["text_hash"]) if row else ""

    def file_text_head(self, file_id: int, limit: int) -> tuple[str, int]:
        row = self.conn.execute(
            "SELECT text_hash FROM files WHERE id = ?", (int(file_id),)
        ).fetchone()
        text_row = _text_row(self.conn, row["text_hash"]) if row else None
        return _row_text_head(text_row, limit) if text_row else ("", 0)


    def packed_negative_mask(self, ids: np.ndarray, terms: list[str]) -> np.ndarray | None:
        if not packed_content.LOCK.acquire(blocking=False):
            return None
        try:
            return packed_content.allowed_mask(self, ids, terms)
        finally:
            packed_content.LOCK.release()

    def iter_file_texts(self, ids: Iterable[int]) -> Iterator[tuple[int, str]]:
        """Stream full texts for candidate files, including those without text.

        Batch only the metadata lookup; SQLite iterates compressed documents
        one at a time so broad explicit filters do not inflate the whole index.
        """
        wanted = list(ids)
        # One-use broad scans should not evict already-hot snippet blocks.
        # Small targeted predicates keep the established cache admission.
        admit_blocks = (len(wanted) < 256
                        or os.environ.get("AUTOFIND_SCAN_LOCAL_BLOCK_CACHE", "0") != "1")
        scan_cache: OrderedDict[bytes, str] | None = None if admit_blocks else OrderedDict()
        for start in range(0, len(wanted), 200):
            batch = wanted[start:start + 200]
            rows = self.conn.execute(
                "SELECT f.id AS file_id, t.hash, t.raw_len, t.block_size, t.offsets, t.data "
                "FROM files f LEFT JOIN file_texts t ON t.hash = f.text_hash "
                f"WHERE f.id IN ({','.join('?' * len(batch))})", batch,
            )
            for row in rows:
                yield int(row["file_id"]), (
                    _row_text(row, admit_blocks=admit_blocks, scan_cache=scan_cache)
                    if row["hash"] is not None else ""
                )

    def iter_matching_file_ids(
        self, ids: Collection[int], predicate: Callable[[str], bool],
    ) -> Iterator[int]:
        """Evaluate a deterministic text-only predicate over canonical files.

        Larger streaming batches amortize SQL setup for broad filters. Within
        one SQLite cursor snapshot, copies referencing the same plaintext
        text row have the same verdict; retain only a boolean, never a blob.
        """
        if len(ids) < 512 or not self.readonly or self.sealed:
            for fid, text in self.iter_file_texts(ids):
                accepted = predicate(text)
                # Drop the full decoded document before requesting the next
                # one; the generator-expression loop otherwise keeps its text
                # local alive during the next decompression.
                del text
                if accepted:
                    yield fid
            return
        wanted = list(ids)
        admit_blocks = os.environ.get("AUTOFIND_SCAN_LOCAL_BLOCK_CACHE", "0") != "1"
        scan_cache: OrderedDict[bytes, str] | None = None if admit_blocks else OrderedDict()
        try:
            batch_size = max(1, min(2000, self.conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)))
        except (AttributeError, sqlite3.Error):
            batch_size = 200
        empty_matches = predicate("")
        # A bounded existence probe avoids the extra per-document memo
        # bookkeeping on a narrow selection in a large unique-text corpus.
        # This is only an optimization choice, never candidate admission.
        reuse_verdicts = self.conn.execute(
            "SELECT 1 FROM file_texts LIMIT 1 OFFSET ?", (len(wanted) - 1,),
        ).fetchone() is None
        # If the canonical empty document cannot satisfy this predicate, an
        # absent text reference cannot contribute. Keep the same snapshot join
        # and validation for present text, but avoid transferring null rows.
        join = "LEFT JOIN" if empty_matches else "JOIN"
        restriction = "" if empty_matches else " AND f.text_hash IS NOT NULL"
        for start in range(0, len(wanted), batch_size):
            batch = wanted[start:start + batch_size]
            rows = self.conn.execute(
                "SELECT f.id AS file_id, t.hash, t.raw_len, t.block_size, t.offsets, t.data "
                f"FROM files f {join} file_texts t ON t.hash = f.text_hash "
                f"WHERE f.id IN ({','.join('?' * len(batch))})" + restriction, batch,
            )
            verdicts: dict[str, bool] = {}
            for row in rows:
                digest = row["hash"]
                if digest is None:
                    accepted = empty_matches
                elif not reuse_verdicts or vault_mod.Vault.is_sealed(row["data"]):
                    # Never memoize evidence derived from encrypted data.
                    accepted = predicate(_row_text(row, admit_blocks=admit_blocks, scan_cache=scan_cache))
                elif digest in verdicts:
                    accepted = verdicts[digest]
                else:
                    accepted = predicate(_row_text(row, admit_blocks=admit_blocks, scan_cache=scan_cache))
                    verdicts[digest] = accepted
                if accepted:
                    yield int(row["file_id"])

    def replace_chunks(
        self,
        file_id: int,
        text: str | Sequence[str],
        spans: Sequence[tuple[int, int]] | np.ndarray | None = None,
        vectors: np.ndarray | None = None,
        packed: tuple[bytes, int, int, bytes, bytes] | None = None,
        fresh: bool = False,
        *, doc_date: str | object | None = _DOC_DATE_UNKNOWN,
        reference_prepared: bool = False,
        retain_identical_text: bool = False,
        retain_verified_blob: bool = False,
        prepared_vector_bits: tuple[int, bytes] | None = None,
    ) -> int:
        """Write one document: its text once, its chunk spans, its vector.

        `text` is the extracted document; `spans` are half-open offsets into
        its normalised form (`core.chunker.chunk_spans`). A plain list of chunk
        strings is still accepted — the spans are then their newline join —
        which keeps older callers and tests honest without a second code path.

        `vectors` may be one document vector, a per-chunk matrix (mean-pooled
        here) or None. Only the file-level result is stored.
        `doc_date=None` means extraction examined the date and found none;
        omitting doc_date leaves it unknown for compatibility backfill.
        `reference_prepared` is only for the paired fresh insert within the
        same savepoint, where the packed digest and date receipt were set.
        `retain_identical_text` is only for ordinary prepared text updates;
        `retain_verified_blob` additionally requires exact packed row equality
        before keeping a prepared non-text document. Force reindex and sealed
        indexes preserve their existing rewrite behavior.
        `prepared_vector_bits` is an alternative to float vectors for a worker
        that already packed exactly the same file-level sign bits.
        """
        if isinstance(spans, np.ndarray):
            # Older callers pass the vector matrix as the third positional
            # argument (`replace_chunks(fid, chunks, matrix)`); it is a vector,
            # never a span list.
            if vectors is None:
                vectors = spans
            spans = None
        if prepared_vector_bits is not None:
            dim, bits = prepared_vector_bits
            if (vectors is not None or type(dim) is not int or dim <= 0
                    or type(bits) is not bytes or len(bits) != filevec.packed_size(dim)):
                raise ValueError("invalid prepared vector bits")
        if not isinstance(text, str):
            parts = [str(part).strip() for part in text]
            # Normalise the join first so the spans below index the same string
            # that is stored (normalize strips the ends).
            document = normalize("\n".join(parts))
            spans, position = [], 0
            for part in parts:
                spans.append((position, position + len(part)))
                position += len(part) + 1
        else:
            document = normalize(text)
        if spans is None:
            spans = chunk_spans(document)
        if not fresh:
            # Raw bytes can change (e.g. CRLF/LF) while normalized content
            # still hashes to the same packed document. Keep that existing
            # blob across the atomic replacement; chunks, vectors, receipts
            # and metadata are rebuilt normally. The normal INSERT below
            # also repairs a missing blob. Explicit/legacy and sealed writes
            # retain their original repack/re-encryption semantics.
            retained = packed[0] if (retain_identical_text and packed is not None
                                     and document and spans and not self.sealed) else None
            # For sub-page blobs the extra equality read can cost more than
            # the avoided rewrite. Keep the optional proof to large payloads.
            verified = packed if (self._retain_verified_blob and retain_verified_blob and packed is not None
                                  and len(packed[4]) >= 4096 and document and spans and not self.sealed) else None
            self._drop_chunks_of(file_id, retain_hash=retained, retain_packed=verified)
        self._advance_bm25_content_revision()
        if not document or not spans:
            self._set_text_reference(file_id, None, doc_date)
            self._invalidate_vectors()
            return 0

        digest, raw_len, block_size, offsets, data = (
            packed if packed is not None else _pack_text(document)
        )
        # Content-addressed: a second copy of the same document costs one row
        # in `files`, not another copy of its text or its postings. Under
        # seal the blob goes down as AES-256-GCM ciphertext (the digest stays
        # a plaintext-content hash - a list of content hashes leaks nothing).
        if self.sealed:
            vault = vault_mod.current()
            if vault is None:
                raise vault_mod.VaultError(
                    "the index is sealed but the vault key is not loaded"
                )
            data = vault.seal(data)
        self.conn.execute(
            "INSERT INTO file_texts(hash, raw_len, block_size, offsets, data) "
            "VALUES(?,?,?,?,?) ON CONFLICT(hash) DO NOTHING",
            (digest, raw_len, block_size, offsets, data),
        )
        if not (fresh and reference_prepared):
            self._set_text_reference(file_id, digest, doc_date)
        chunk_rows = [
            (int(file_id), order, int(start), int(end) - int(start))
            for order, (start, end) in enumerate(spans)
        ]
        if len(chunk_rows) == 1:
            last_id = int(cast(int, self.conn.execute(
                "INSERT INTO chunks(file_id, ord, start, len) VALUES(?,?,?,?)",
                chunk_rows[0],
            ).lastrowid))
        else:
            self.conn.executemany(
                "INSERT INTO chunks(file_id, ord, start, len) VALUES(?,?,?,?)",
                chunk_rows,
            )
            # One writer owns this connection, so these rows occupy the final
            # `len(chunk_rows)` rowids. Keep the existing batched path for files
            # split into several chunks.
            last_id = int(self.conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        count = len(chunk_rows)
        chunk_ids = list(range(last_id - count + 1, last_id + 1))
        if not self.sealed:
            if count > FTS_WRITE_BATCH_ROWS:
                # This document flushes immediately. Keep only offsets into its
                # immutable text until SQLite requests each posting, rather than
                # another document-sized list of transformed strings. Descriptors
                # survive a failed flush exactly like eager pending rows.
                self._pending_fts_rows.extend(
                    (chunk_id, (document, int(start), int(end)))
                    for chunk_id, (start, end) in zip(chunk_ids, spans)
                )
            else:
                fts_rows = [
                    (chunk_id, cjk_bigrams(document[int(start):int(end)]))
                    for chunk_id, (start, end) in zip(chunk_ids, spans)
                ]
                self._pending_fts_rows.extend(fts_rows)
            if len(self._pending_fts_rows) >= FTS_WRITE_BATCH_ROWS:
                self._flush_pending_fts()
        packed_vector = prepared_vector_bits
        if packed_vector is None and vectors is not None:
            vector = filevec.mean_pool(np.asarray(vectors, dtype=np.float32))
            if vector.size:
                packed_vector = (int(vector.shape[0]), filevec.to_bits(vector))
        if packed_vector is not None:
            self.conn.execute(
                "INSERT INTO file_vectors(file_id, dim, bits) VALUES(?,?,?) "
                "ON CONFLICT(file_id) DO UPDATE SET dim=excluded.dim, bits=excluded.bits",
                (int(file_id), *packed_vector),
            )
        self._invalidate_vectors()
        return len(chunk_ids)

    def _drop_chunks_of(
        self, file_id: int, *, retain_hash: bytes | None = None,
        retain_packed: tuple[bytes, int, int, bytes, bytes] | None = None,
    ) -> None:
        file_id = int(file_id)
        row = self.conn.execute(
            "SELECT text_hash FROM files WHERE id = ?", (file_id,)
        ).fetchone()
        old_hash = row["text_hash"] if row else None
        old_ids = [int(row["id"]) for row in self.conn.execute(
            "SELECT id FROM chunks WHERE file_id = ?", (file_id,)
        )]
        # A buffered posting must be published before its own deletion, but
        # flushing every unrelated posting here destroys FTS batching across
        # changed documents. Pending IDs are ascending: they still exist in
        # chunks, so new SQLite row IDs are allocated above them; replacing
        # any pending ID first flushes the buffer. A savepoint rollback restores
        # the previous buffer and matching chunk rows together.
        pending = self._pending_fts_rows
        if (old_ids and pending and max(old_ids) >= pending[0][0]
                and min(old_ids) <= pending[-1][0]):
            old_set = set(old_ids)
            if any(rowid in old_set for rowid, _ in pending):
                self._flush_pending_fts()
        if old_ids:
            # Sealed mode dropped the FTS tables entirely (their postings are
            # plaintext); touching them here would raise "no such table" on
            # every update of an already-indexed file.
            if self._fts_delete and not self.sealed:
                self.conn.executemany(
                    "DELETE FROM chunks_fts WHERE rowid = ?", [(i,) for i in old_ids]
                )
            elif not self.sealed:
                # Pre-3.43 SQLite: a contentless table can only unindex a row
                # through the `'delete'` command, which wants the text back.
                rows = self.conn.execute(
                    "SELECT id, start, len FROM chunks WHERE file_id = ? ORDER BY ord",
                    (file_id,),
                ).fetchall()
                text = self.text_of(old_hash)
                self.conn.executemany(
                    "INSERT INTO chunks_fts(chunks_fts, rowid, text) VALUES('delete', ?, ?)",
                    [
                        (
                            int(chunk["id"]),
                            cjk_bigrams(
                                text[int(chunk["start"]):int(chunk["start"]) + int(chunk["len"])]
                            ),
                        )
                        for chunk in rows
                    ],
                )
            self.conn.execute("DELETE FROM chunks WHERE file_id = ?", (file_id,))
        self.conn.execute("DELETE FROM file_vectors WHERE file_id = ?", (file_id,))
        if old_hash and old_hash != retain_hash:
            # Compare immediately before GC, under the same file savepoint.
            # Only an exact layout and payload match may remain for a prepared
            # non-text rewrite: a legacy/corrupt blob still follows normal GC.
            if retain_packed is not None and old_hash == retain_packed[0] and self.conn.execute(
                "SELECT 1 FROM file_texts WHERE hash=? AND raw_len=? AND block_size=? "
                "AND offsets=? AND data=?", retain_packed,
            ).fetchone() is not None:
                return
            still = self.conn.execute(
                "SELECT 1 FROM files WHERE text_hash = ? AND id <> ? LIMIT 1",
                (old_hash, file_id),
            ).fetchone()
            if still is None:
                self.conn.execute("DELETE FROM file_texts WHERE hash = ?", (old_hash,))

    def _drop_image_of(self, file_id: int) -> None:
        image = self.conn.execute("SELECT id FROM images WHERE file_id = ?", (file_id,)).fetchone()
        if image:
            image_id = int(image["id"])
            self.conn.execute(
                "DELETE FROM vectors WHERE owner_type='image' AND owner_id = ?", (image_id,)
            )
            if self._image_vec_backend == "sqlite-vec":
                _image_vec_delete(self.conn, image_id)
            self.conn.execute("DELETE FROM images WHERE id = ?", (image_id,))
            self._invalidate_vectors()

    def _refresh_empty_name_only(
        self, path: str, size: int, mtime: float, sha256, kind: str,
    ) -> int | None:
        """Refresh only a proven empty row under the current writer lock."""
        self._begin_write()
        dirpath, name = _split_path(path)
        # Keep the ordinary UPSERT's metadata exactly. If any stale content,
        # receipt, symbol or image exists, this conditional UPDATE touches
        # nothing and the caller follows the complete existing cleanup path.
        row = self.conn.execute(
            "UPDATE file_rows SET char_mask=?,size=?,mtime=?,sha256=?,kind=?,indexed_at=? "
            "WHERE dir_id=(SELECT dir_id FROM dirs WHERE path=?) AND name=? AND text_hash IS NULL "
            "AND doc_date IS NULL AND doc_date_checked_year=0 AND doc_date_checked_hash IS NULL "
            "AND NOT EXISTS(SELECT 1 FROM chunks WHERE file_id=file_rows.id) "
            "AND NOT EXISTS(SELECT 1 FROM file_vectors WHERE file_id=file_rows.id) "
            "AND NOT EXISTS(SELECT 1 FROM symbols WHERE file_id=file_rows.id) "
            "AND NOT EXISTS(SELECT 1 FROM images WHERE file_id=file_rows.id) RETURNING id",
            (char_mask(name), size, mtime, sha256, kind, time.time(), dirpath, name),
        ).fetchone()
        if row is None:
            return None
        # Preserve the old empty replacement's immediate cache revision and
        # local vector invalidation. Use the same monotonic writer: a raw
        # wall-clock value could undo an earlier content change's marker.
        self._write_content_revision()
        self._invalidate_vectors()
        return int(row[0])

    def record_name_only(
        self, path: str, size: int, mtime: float, sha256, kind: str, *, expect_new: bool = False,
    ) -> int:
        # Content may have disappeared (empty text or an image replaced with a
        # duplicate). Keep the file ID but clear all former derived data.
        if (not expect_new and not self.is_new(path) and kind == "other" and sha256 in ("", b"")
                and not self.sealed and sqlite3.sqlite_version_info >= (3, 35, 0)):
            file_id = self._refresh_empty_name_only(path, size, mtime, sha256, kind)
            if file_id is not None:
                return file_id
        if expect_new:
            # The scan hint may be stale. Use the same guarded insert as a
            # prepared document: only an actual insert can omit old-row cleanup.
            file_id, fresh = self.upsert_prepared_file(path, size, mtime, sha256, kind, expect_new=True)
            if fresh:
                return file_id
            clear_derived = True
        else:
            existing = None if self.is_new(path) else self.get_file(path)
            file_id = self.upsert_file(path, size, mtime, sha256, kind)
            clear_derived = existing is not None
        if clear_derived:
            self.replace_chunks(file_id, "", [], doc_date=None)
            self.replace_symbols(file_id, [])
            self._drop_image_of(file_id)
        return file_id

    def drop_file(self, file_id: int) -> None:
        self._drop_chunks_of(file_id)
        self._advance_bm25_content_revision()
        self._drop_image_of(file_id)
        self.conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
        self._invalidate_vectors()

    @staticmethod
    def _within_roots(path: str, roots) -> bool:
        """True when a stored path lives under one of the indexed roots."""
        target = os.path.normcase(os.path.abspath(path))
        for root in roots:
            base = os.path.normcase(os.path.abspath(str(root)))
            if target == base or target.startswith(base.rstrip(os.sep) + os.sep):
                return True
        return False

    def prune(self, known_paths: Container[str], roots=None) -> int:
        """Drop disappeared files from the indexed roots only.

        Without `roots` this keeps the historical whole-index behaviour;
        callers that index one folder must pass it, otherwise the second root
        (with its pins, tags and notes) is wiped on every `--prune` run.
        """
        removed = 0
        # Normalize the roots once instead of once for each indexed path.
        # Keep the existing normcase/abspath and separator boundary semantics.
        bases = (
            {os.path.normcase(os.path.abspath(str(root))) for root in roots}
            if roots is not None else None
        )
        if bases == set():
            return 0
        prefixes = tuple(base.rstrip(os.sep) + os.sep for base in bases or ())
        for row in iter_file_path_rows(self.conn):
            path = str(row["path"])
            if bases is not None:
                target = os.path.normcase(os.path.abspath(path))
                if target not in bases and not target.startswith(prefixes):
                    continue
            if path not in known_paths:
                self.drop_file(int(row["id"]))
                removed += 1
        return removed

    def _commit_transaction(self) -> None:
        self._flush_content_revision()
        # Every controlled Store-owned commit must release the v2 guard in
        # the same SQLite transaction, including seal/unseal/reseal paths.
        if getattr(self, "_generation_batch_started", False):
            store_generation.finish_batch(self.conn)
        self.conn.commit()
        self._generation_batch_started = False

    def commit(self) -> None:
        self._flush_pending_fts()
        self._commit_transaction()

    def rollback(self) -> None:
        self._pending_fts_rows.clear()
        self._content_revision_dirty = False
        self.conn.rollback()
        self._generation_batch_started = False

    def _flush_pending_fts(self) -> None:
        if not self._pending_fts_rows:
            return
        rows = self._pending_fts_rows
        # Do not consume the retained pending list. On SQL failure the savepoint
        # rolls back postings, and the same descriptors can be attempted again.
        def sql_iter() -> Iterator[tuple[int, str]]:
            # Repeated non-ASCII passages (especially CJK bigrams) need the
            # same deterministic transform. Cache a bounded number only during
            # this flush; stop probing unique documents after 256 misses.
            cache: dict[str, str] | None = {}
            attempts = 0
            saw_hit = False
            for rowid, part in rows:
                if isinstance(part, str):
                    yield rowid, part
                    continue
                raw = part[0][part[1]:part[2]]
                if cache is not None and not raw.isascii() and len(raw) <= 4096:
                    attempts += 1
                    transformed = cache.get(raw)
                    if transformed is None:
                        transformed = cjk_bigrams(raw)
                        if len(cache) < 128:
                            cache[raw] = transformed
                    else:
                        saw_hit = True
                    if attempts >= 256 and not saw_hit:
                        cache = None
                else:
                    transformed = cjk_bigrams(raw)
                yield rowid, transformed

        sql_rows = rows if all(isinstance(part, str) for _, part in rows) else sql_iter()
        self.conn.execute("SAVEPOINT autofind_pending_fts")
        try:
            self.conn.executemany(
                "INSERT INTO chunks_fts(rowid, text) VALUES(?,?)", sql_rows
            )
            self.conn.execute("RELEASE autofind_pending_fts")
        except BaseException:
            try:
                self.conn.execute("ROLLBACK TO autofind_pending_fts")
            except sqlite3.Error:
                pass
            try:
                self.conn.execute("RELEASE autofind_pending_fts")
            except sqlite3.Error:
                pass
            raise
        self._pending_fts_rows = []

    # ---------------------------------------------------------------- images

    def image_by_sha(self, sha256: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM images WHERE sha256 = ?", (sha256,)).fetchone()

    def live_image_twin(self, sha256, path: str) -> sqlite3.Row | None:
        return self._live_image_twin(sha256, path, include_payload=True)

    def has_live_image_twin(self, sha256, path: str) -> bool:
        """Existence checks never load the canonical thumbnail or OCR blob."""
        return self._live_image_twin(sha256, path, include_payload=False) is not None

    def _live_image_twin(self, sha256, path: str, *, include_payload: bool) -> sqlite3.Row | None:
        # A stale image row is not a usable canonical copy. Metadata from the
        # actual file must still match the generation represented by the row.
        columns = "*" if include_payload else "path,size,mtime"
        for row in self.conn.execute(f"SELECT {columns} FROM images WHERE sha256 = ? AND path <> ?", (sha256, path)):
            try:
                stamp = Path(row["path"]).stat()
            except OSError:
                continue
            if stamp.st_size == row["size"] and abs(stamp.st_mtime - row["mtime"]) < 1e-6:
                return row
        return None

    def image_payload_available(self, path: str) -> bool:
        # Existence/digest validation does not need thumbnail, OCR or other
        # image blobs. Resolve both rows in one indexed statement.
        dirpath, name = _split_path(path)
        row = self.conn.execute(
            "SELECT r.sha256, i.id AS image_id, i.sha256 AS image_digest "
            "FROM file_rows r JOIN dirs d ON d.dir_id=r.dir_id "
            "LEFT JOIN images i ON i.file_id=r.id WHERE d.path=? AND r.name=? LIMIT 1",
            (dirpath, name),
        ).fetchone()
        if row is None:
            return False
        if row["image_id"] is not None and row["image_digest"] == row["sha256"]:
            return True
        return self.has_live_image_twin(row["sha256"], path)

    def image_by_file_id(self, file_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM images WHERE file_id = ?", (file_id,)).fetchone()

    def duplicate_images(self, limit: int = 30, per_group: int = 500) -> list[dict]:
        """Exact copies: same file name, same byte size and same digest.

        The perceptual hash is deliberately not used here — it groups screens
        that merely look alike, which is not what "duplicate" means in this
        report. Exact copies are byte-identical, so the digest settles it, and
        the name and size keep unrelated images with a digest collision out.
        """
        if (os.environ.get("AUTOFIND_BOUNDED_DUPLICATE_IMAGES", "0") == "1"
                and limit >= 0 and per_group >= 0):
            return self._duplicate_images_bounded(limit, per_group)
        rows = self.conn.execute(
            "SELECT id AS file_id, path, size, mtime, sha256 FROM files "
            "WHERE kind = 'image' ORDER BY id"
        ).fetchall()
        groups: dict[tuple[str, int, str], list[dict]] = {}
        for row in rows:
            path = str(row["path"])
            name = basename(path).casefold()
            key = (name, int(row["size"]), str(row["sha256"]))
            groups.setdefault(key, []).append({
                "file_id": int(row["file_id"]),
                "path": path,
                "size": int(row["size"] or 0),
                "mtime": float(row["mtime"] or 0.0),
            })

        duplicates = [items for items in groups.values() if len(items) > 1]
        duplicates.sort(key=lambda items: (-len(items), basename(items[0]["path"]).casefold()))
        return [
            {
                "name": basename(items[0]["path"]),
                "kind": "image",
                "items": items[:per_group],
                "keep": _best_copy(items)["file_id"],
            }
            for items in duplicates[:limit]
        ]

    def _duplicate_images_bounded(self, limit: int, per_group: int) -> list[dict]:
        if not limit:
            return []
        # SQLite groups lightweight keys before Python builds any item dicts.
        # Python functions preserve the exact casefold and legacy SHA spelling
        # used by the original implementation, including mixed BLOB/text rows.
        self.conn.create_function("af_dup_image_name", 1, lambda path: basename(str(path)).casefold(),
                                  deterministic=True)
        self.conn.create_function("af_dup_image_sha", 1, str, deterministic=True)
        self.conn.create_function("af_dup_image_size", 1, int, deterministic=True)
        snapshot = not self.conn.in_transaction
        if snapshot:
            self.conn.execute("BEGIN")
        try:
            keys = self.conn.execute(
                "SELECT af_dup_image_name(path),af_dup_image_size(size),af_dup_image_sha(sha256),"
                "COUNT(*),MIN(id) FROM files WHERE kind='image' GROUP BY 1,2,3 HAVING COUNT(*)>1 "
                "ORDER BY 4 DESC,1,5 LIMIT ?", (limit,),
            ).fetchall()
            wanted: dict[tuple[str, int, str], dict] = {
                (name, size, digest): {"name": None, "kind": "image", "items": [], "keep": None}
                for name, size, digest, _, _ in keys
            }
            best: dict[tuple[str, int, str], dict] = {}
            if not wanted:
                return []
            # Skip unique digest/size pairs in SQLite before constructing any
            # path strings in Python. Wide custom limits still fall back to a
            # bounded streaming scan instead of exceeding SQL parameters.
            pairs = {(size, digest) for _, size, digest in wanted}
            sql = "SELECT id AS file_id,path,size,mtime,sha256 FROM files WHERE kind='image'"
            params: tuple = ()
            if len(pairs) <= 400:
                sql += (" AND (af_dup_image_size(size),af_dup_image_sha(sha256)) IN (VALUES "
                        + ",".join("(?,?)" for _ in pairs) + ")")
                params = tuple(value for pair in pairs for value in pair)
            cursor = self.conn.execute(sql + " ORDER BY id", params)
            try:
                for row in cursor:
                    path = str(row["path"])
                    key = (basename(path).casefold(), int(row["size"]), str(row["sha256"]))
                    group = wanted.get(key)
                    if group is None:
                        continue
                    item = {"file_id": int(row["file_id"]), "path": path,
                            "size": int(row["size"] or 0), "mtime": float(row["mtime"] or 0.0)}
                    if group["name"] is None:
                        group["name"] = basename(path)
                    if len(group["items"]) < per_group:
                        group["items"].append(item)
                    previous = best.get(key)
                    best[key] = item if previous is None else _best_copy((previous, item))
            finally:
                cursor.close()
            for key, group in wanted.items():
                group["keep"] = best[key]["file_id"]
            return list(wanted.values())
        finally:
            if snapshot:
                self.conn.rollback()

    @contextmanager
    def _duplicate_document_rows(self, scan_limit: int) -> Iterator[tuple[int, Iterable[sqlite3.Row]]]:
        query = (
            "FROM files f JOIN file_texts t ON t.hash=f.text_hash "
            "WHERE f.kind != 'image' ORDER BY f.mtime DESC, f.id LIMIT ?"
        )
        if os.environ.get("AUTOFIND_STREAM_DUPLICATE_DOCS", "0") != "1":
            rows = self.conn.execute(
                "SELECT f.id,f.path,f.size,f.mtime,t.hash,t.raw_len,t.block_size,t.offsets,t.data "
                + query, (scan_limit,),
            ).fetchall()
            yield len(rows), rows
            return
        # First sort only metadata, then fetch one compressed text BLOB at a
        # time under the same read snapshot. Avoid both the SQLite sorter and
        # Python fetchall retaining every document's full compressed content.
        snapshot = not self.conn.in_transaction
        if snapshot:
            self.conn.execute("BEGIN")
        try:
            metadata = self.conn.execute(
                "SELECT f.id,f.path,f.size,f.mtime,t.rowid " + query, (scan_limit,),
            ).fetchall()

            def stream() -> Iterator[sqlite3.Row]:
                for item in metadata:
                    row = self.conn.execute(
                        "SELECT ? AS id,? AS path,? AS size,? AS mtime,"
                        "t.hash,t.raw_len,t.block_size,t.offsets,t.data "
                        "FROM file_texts t WHERE t.rowid=?", tuple(item),
                    ).fetchone()
                    if row is None:
                        raise RuntimeError("document text vanished inside snapshot")
                    yield row

            yield len(metadata), stream()
        finally:
            if snapshot:
                self.conn.rollback()

    def duplicate_documents(
        self,
        limit: int = 30,
        per_group: int = 500,
        scan_limit: int = 4000,
        progress: Callable[[int, int], None] | None = None,
    ) -> list[dict]:
        """Near-identical documents, grouped by a text fingerprint.

        A copy saved as PDF and as DOCX has different bytes, so the image
        report cannot see it. Each document's first chunks are reduced to a
        64-bit SimHash of three-word shingles; files whose fingerprints differ
        in at most four bits are near-duplicates. SimHash is stable across
        line breaks, headers and reflowing, which is exactly the difference
        between "the same text" and "the same file".

        The scan is newest-first and bounded: a fuzzy pass is a convenience,
        not a reason to walk a 100k-file index on a button press. The optional
        `progress(done, total)` callback fires about 25 times so a caller can
        stream a percentage to the UI while the fingerprints are computed.
        """
        meta: dict[int, dict] = {}
        hashes: dict[int, int] = {}
        # Identical extracted documents reference the very same content row.
        # Reuse its fingerprint only within this snapshot, not across scans
        # or for encrypted rows. The optional streaming path with a caller
        # callback can re-enter its own connection, so retain its old reads.
        by_text: dict[bytes, int] = {}
        reuse_text = (
            not self.sealed
            and (progress is None or os.environ.get("AUTOFIND_STREAM_DUPLICATE_DOCS", "0") != "1")
        )
        with self._duplicate_document_rows(scan_limit) as (total, rows):
            repeated: set[bytes] | None = None
            if reuse_text and isinstance(rows, list) and total <= 4096:
                # The default eager scan already owns these rows. Avoid
                # admitting unique digests to the memo on typical corpora.
                repeated = {
                    digest for digest, count in Counter(row["hash"] for row in rows).items()
                    if count > 1 and isinstance(digest, bytes) and len(digest) == 32
                }
                reuse_text = bool(repeated)
            step = max(1, total // 25)
            if progress is not None:
                progress(0, total)
            for done, row in enumerate(rows, 1):
                file_id = int(row["id"])
                meta[file_id] = {
                    "file_id": file_id,
                    "path": str(row["path"]),
                    "size": int(row["size"] or 0),
                    "mtime": float(row["mtime"] or 0.0),
                }
                # Only the head of each document participates in SimHash.
                digest = row["hash"] if reuse_text else None
                if (
                    isinstance(digest, bytes) and len(digest) == 32
                    and (repeated is None or digest in repeated)
                    and not vault_mod.Vault.is_sealed(row["data"])
                ):
                    cached = by_text.get(digest)
                    if cached is None:
                        value = _simhash(_row_slice(row, 0, 8000))
                        if len(by_text) < 4096:
                            by_text[digest] = value
                    else:
                        value = cached
                else:
                    value = _simhash(_row_slice(row, 0, 8000))
                if value:
                    hashes[file_id] = value
                if progress is not None and (done % step == 0 or done == total):
                    progress(done, total)
        if len(hashes) < 2:
            return []

        # Four 16-bit bands: two fingerprints within 4 bits differ in at most
        # four bands, so at least one band is identical. Bucketing by band turns
        # the quadratic comparison into a handful of small lists.
        bands: dict[tuple[int, int], list[int]] = {}
        for file_id, value in hashes.items():
            for band in range(4):
                key = (band, (value >> (band * 16)) & 0xFFFF)
                bands.setdefault(key, []).append(file_id)

        parent: dict[int, int] = {file_id: file_id for file_id in hashes}

        def find(node: int) -> int:
            while parent[node] != node:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        def union(left: int, right: int) -> None:
            root_left, root_right = find(left), find(right)
            if root_left != root_right:
                parent[root_right] = root_left

        for members in bands.values():
            if len(members) < 2 or len(members) > 60:
                continue
            for index, left in enumerate(members):
                for right in members[index + 1:]:
                    if (hashes[left] ^ hashes[right]).bit_count() <= 4:
                        union(left, right)

        grouped: dict[int, list[int]] = {}
        for file_id in hashes:
            grouped.setdefault(find(file_id), []).append(file_id)
        groups = [ids for ids in grouped.values() if len(ids) > 1]
        groups.sort(key=len, reverse=True)
        out: list[dict] = []
        for ids in groups[:limit]:
            items = [meta[file_id] for file_id in ids]
            items.sort(key=lambda item: basename(item["path"]).casefold())
            out.append({
                "name": basename(items[0]["path"]),
                "kind": "doc",
                "items": items[:per_group],
                "keep": _best_copy(items, prefer_size=True)["file_id"],
            })
        return out

    def image_meta(self, file_ids: Iterable[int]) -> dict[int, tuple[int, int, int]]:
        """(width, height, phash) per file, in one query.

        The listing path builds its rows from the name index and has no image
        data; fetching it one file at a time would be a query per screenshot.
        """
        ids = [int(file_id) for file_id in file_ids]
        if not ids:
            return {}
        out: dict[int, tuple[int, int, int]] = {}
        # 5,000 ids per SELECT instead of 500: a 52k-row listing issued 106
        # round-trips and spent ~164 ms in fetch() alone. Well under SQLite's
        # default 32,766 bound-variable limit.
        batch = 5000
        for start in range(0, len(ids), batch):
            block = ids[start:start + batch]
            rows = self.conn.execute(
                "SELECT file_id, width, height, phash FROM images WHERE file_id IN "
                f"({','.join('?' * len(block))})",
                block,
            ).fetchall()
            for row in rows:
                out[int(row["file_id"])] = (
                    int(row["width"] or 0), int(row["height"] or 0), int(row["phash"] or 0)
                )
        return out

    def upsert_image(
        self,
        path: str,
        file_id: int,
        sha256: str,
        width: int,
        height: int,
        size: int,
        mtime: float,
        thumb: bytes | None,
        ocr_text: str | None,
        ocr_engine: str | None,
        vector: np.ndarray | None,
        phash: int = 0,
        ocr_boxes: str | None = None,
    ) -> int:
        self.conn.execute(
            "INSERT INTO images(path, file_id, sha256, width, height, size, mtime, thumb, ocr_text, "
            "ocr_boxes, ocr_engine, phash, indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET file_id=excluded.file_id, sha256=excluded.sha256, "
            "width=excluded.width, height=excluded.height, size=excluded.size, mtime=excluded.mtime, "
            "thumb=excluded.thumb, ocr_text=excluded.ocr_text, ocr_engine=excluded.ocr_engine, "
            "ocr_boxes=excluded.ocr_boxes, phash=excluded.phash, indexed_at=excluded.indexed_at",
            (path, file_id, sha256, width, height, size, mtime,
             *self._seal_pair(thumb, ocr_text), self._seal_optional_text(ocr_boxes),
             ocr_engine, int(phash), time.time()),
        )
        row = self.conn.execute("SELECT id FROM images WHERE path = ?", (path,)).fetchone()
        image_id = int(row["id"])
        self.conn.execute("DELETE FROM vectors WHERE owner_type='image' AND owner_id = ?", (image_id,))
        if self._image_vec_backend == "sqlite-vec":
            _image_vec_delete(self.conn, image_id)
        if vector is not None:
            self.conn.execute(
                "INSERT INTO vectors(owner_type, owner_id, dim, vec) VALUES('image',?,?,?)",
                (image_id, int(vector.shape[0]), vecstore.quantize_vector(vector)),
            )
            if self._image_vec_backend == "sqlite-vec":
                _image_vec_write(self.conn, image_id, vector)
        self._invalidate_vectors()
        return image_id

    def sha256_for(self, file_ids: Iterable[int]) -> dict[int, str]:
        """Content hash per file, in blocks — grouping collapses copies by it."""
        ids = [int(file_id) for file_id in file_ids]
        if not ids:
            return {}
        out: dict[int, str] = {}
        # 5,000 ids per SELECT instead of 500: a 52k-row listing issued 106
        # round-trips and spent ~164 ms in fetch() alone. Well under SQLite's
        # default 32,766 bound-variable limit.
        batch = 5000
        for start in range(0, len(ids), batch):
            block = ids[start:start + batch]
            rows = self.conn.execute(
                "SELECT id, sha256 FROM files WHERE id IN "
                f"({','.join('?' * len(block))})",
                block,
            ).fetchall()
            for row in rows:
                if row["sha256"]:
                    out[int(row["id"])] = str(row["sha256"])
        return out

    def missing_phash(self, limit: int = 100_000) -> list[sqlite3.Row]:
        """Images indexed before `phash` existed, newest first.

        `phash` arrived in schema v4, so an index built by an older version has
        the column and nothing in it. Re-indexing would redo OCR for every
        screenshot; a hash backfill only reopens the file and reads the pixels.
        """
        return self.conn.execute(
            "SELECT i.id, i.path FROM images i LEFT JOIN files f ON f.id = i.file_id "
            "WHERE i.phash IS NULL ORDER BY f.mtime DESC LIMIT ?",
            (int(limit),),
        ).fetchall()

    def set_phash(self, image_id: int, phash: int) -> None:
        self.conn.execute("UPDATE images SET phash = ? WHERE id = ?", (int(phash), int(image_id)))

    def _seal_pair(self, thumb: bytes | None, ocr_text: str | None) -> tuple:
        return sealed_store.seal_pair(self.sealed, thumb, ocr_text)

    def _seal_optional_text(self, value):
        return sealed_store.seal_optional_text(self.sealed, value)

    def _unseal_text(self, value) -> str:
        return sealed_store.unseal_text(value)
    def thumb(self, file_id: int) -> bytes | None:
        row = self.conn.execute("SELECT thumb FROM images WHERE file_id = ?", (file_id,)).fetchone()
        if not row or not row["thumb"]:
            return None
        return sealed_store.open_blob(bytes(row["thumb"]))

    def image_count(self) -> int:
        """Cheap guard for the visual channel: an imageless corpus must never
        pay for loading an image/text embedder."""
        return int(self.conn.execute("SELECT COUNT(*) FROM images").fetchone()[0])

    def image_rows(self, limit: int = 200, offset: int = 0) -> list[sqlite3.Row]:
        # A shallow page can often be proved entirely inside a bounded
        # prefix of the existing file-mtime index. Exclude the cutoff tie
        # itself; a full page then outranks every omitted file, including
        # orphan images (whose canonical files.mtime is NULL). The probe is
        # one SQL snapshot and never assumes that every recent file is an image.
        # Tiny image sets are cheaper to enumerate directly than probing files.
        if (limit > 0 and offset >= 0 and offset + limit <= 2048
                and self.conn.execute("SELECT 1 FROM images LIMIT 1 OFFSET 511").fetchone() is not None):
            try:
                rows = self.conn.execute(
                    "SELECT i.id, i.path, i.width, i.height, i.ocr_text, i.file_id, chosen.mtime "
                    "FROM (SELECT i.id, r.mtime FROM file_rows r INDEXED BY idx_files_mtime "
                    "CROSS JOIN images i INDEXED BY idx_images_file ON i.file_id = r.id "
                    "CROSS JOIN dirs d ON d.dir_id = r.dir_id "
                    "WHERE r.mtime > COALESCE((SELECT mtime FROM file_rows INDEXED BY idx_files_mtime "
                    "ORDER BY mtime DESC LIMIT 1 OFFSET 4096), ?) "
                    "ORDER BY r.mtime DESC, i.id ASC LIMIT ? OFFSET ?) chosen "
                    "JOIN images i ON i.id = chosen.id ORDER BY chosen.mtime DESC, chosen.id ASC",
                    (float("-inf"), limit, offset),
                ).fetchall()
                if len(rows) == limit:
                    return rows
            except sqlite3.OperationalError as exc:
                if "no such " not in str(exc):
                    raise

        try:
            # For sparse images, cutoff ties, and deep pages, retain every
            # canonical LEFT JOIN candidate. Sort IDs and mtimes only, so
            # even a deep OFFSET does not stage every image's OCR BLOB.
            # The previous images-table scan returned equal mtimes in rowid
            # order; preserve that order explicitly.
            return self.conn.execute(
                "SELECT i.id, i.path, i.width, i.height, i.ocr_text, i.file_id, chosen.mtime "
                "FROM (SELECT i.id, CASE WHEN d.dir_id IS NOT NULL THEN r.mtime END AS mtime "
                "FROM images i NOT INDEXED LEFT JOIN file_rows r ON r.id = i.file_id "
                "LEFT JOIN dirs d ON d.dir_id = r.dir_id "
                "ORDER BY mtime DESC, i.id ASC LIMIT ? OFFSET ?) chosen "
                "JOIN images i ON i.id = chosen.id ORDER BY chosen.mtime DESC, chosen.id ASC",
                (limit, offset),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such " not in str(exc):
                raise
            # A genuinely read-only legacy index may still have the original
            # files table rather than the compact directory representation.
            return self.conn.execute(
                "SELECT i.id, i.path, i.width, i.height, i.ocr_text, i.file_id, f.mtime "
                "FROM images i LEFT JOIN files f ON f.id = i.file_id ORDER BY f.mtime DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()

    # --------------------------------------------------------------- search

    _bm25_key: tuple | None = None

    def inram_bm25(self, wait: float | None = None) -> bm25mod.InRamBM25 | None:
        """The in-RAM BM25 index for this database, or None until ready.

        Off for one-shot CLI searches (`ram_bm25=False`): at 298k chunks the
        build measured 35 s and ~1.5 GB, and the thread slowed the query that
        started it by holding the GIL. The app and MCP servers are long-lived,
        so there the build pays off on multi-word queries, where FTS5 prefix
        expansion costs ~100 ms.

        The first enabled call kicks a background build; until it lands the
        caller falls back to the FTS5 path, so nothing pays the build in the
        foreground. The cache is module-level: the API server opens a
        short-lived Store per request, and the index must outlive any single
        one of them.

        `wait` is how long this call may block for an in-flight build. A
        query uses the short default: sealing drops FTS, so a rebuild on the
        request thread is the only alternative, and at 763k chunks that turned
        the first search after any index change into a 60+ second hang. The
        boot warm-up passes wait=0 and only starts the build."""
        # Shared rankers are built through a different SQLite connection. A
        # writer can see a future revision and a pinned reader an old snapshot;
        # neither can safely label that background connection's rows. Keep
        # private transactions on their local FTS path rather than publishing
        # a process-wide ranker with the wrong fingerprint. A sealed private
        # transaction has no FTS and must end before shared lexical retrieval;
        # ordinary API/MCP searches use committed read-only Stores.
        if getattr(getattr(self, "conn", None), "in_transaction", False) is True:
            return None
        sealed = self.sealed
        clock = self.generation_token("content") if not sealed else None
        if not sealed and clock is None and store_generation.enabled() and hasattr(self, "conn") and store_generation.tracking_present(self.conn):
            return None  # tracked but unverified: FTS fallback, not stale sidecar
        if clock is not None and clock[4]:
            return None  # persisted seal changed mid-request
        cache_key = (str(self.path), clock) if clock is not None else (str(self.path), *self._stamps())
        if clock is None:
            # Rapid commits can leave identical filesystem timestamps in
            # either mode. A single-file reindex under seal also advances the
            # persisted content revision even when chunk ids are reused.
            cache_key = (*cache_key, self._content_revision())
        # The sidecar works in BOTH modes: sealed (encrypted) and normal
        # (plaintext). The CLI used to pass ram_bm25=False and silently lose
        # the content channel on indexes without FTS; now the sidecar is
        # always consulted first, and cold CLI pays ~100 ms instead of 4 s.
        if not (self._ram_bm25 or sealed):
            # One-shot CLI: only load an existing sidecar, never kick a build.
            # This path shares the module-level `_BM25` with the build branch
            # below (the API uses both modes on the same process), so the
            # cache check and its updates need the same lock.
            with _BM25_LOCK:
                try:
                    key = cache_key
                    if clock is not None and _BM25["key"] == key and _BM25["index"] is not None:
                        return _BM25["index"]
                    fp = self._chunks_fingerprint(clock) if clock is not None else self._chunks_fingerprint()
                except sqlite3.Error:
                    return None
                if _BM25["key"] == key and _BM25["index"] is not None:
                    return _BM25["index"]
                side = self._load_sealed_bm25(fp) if clock is None else None
                if side is not None:
                    _publish_bm25_index_locked(side)
                    _BM25["key"] = key
                    _BM25["source_path"] = key[0]
                    _BM25["fp"] = fp
                    return side
                # The memmap sidecar serves any size without private-RAM cost:
                # a corpus past the RAM gate still gets the fast content channel
                # as long as some earlier server run built its sidecar.
                side = self._load_bm25_memmap(fp)
                if side is not None:
                    _publish_bm25_index_locked(side)
                    _BM25["key"] = key
                    _BM25["fp"] = fp
                    return side
                return None
        try:
            # The stamps move on any commit — this process's or the indexer's —
            # and cost two stat() calls. Identical keys can bypass the
            # structural fingerprint query entirely; when it does run,
            # count and maximum still identify the same chunk snapshot.
            key = cache_key
        except sqlite3.Error:
            return None
        if _BM25["key"] == key and _BM25["index"] is not None:
            return _BM25["index"]
        with _BM25_LOCK:
            if _BM25["key"] == key and _BM25["index"] is not None:
                return _BM25["index"]
            fp = self._chunks_fingerprint(clock) if clock is not None else self._chunks_fingerprint()
            if not sealed and fp[1] < INRAM_BM25_MIN_CHUNKS:
                # Tiny corpus: FTS5 is already the fast path, and a sidecar
                # written by a daemon thread outlives short-lived test indexes.
                return None
            cache_path = _BM25.get("source_path") or (_BM25.get("key") or (None,))[0]
            build_token = (key[0], fp)
            if cache_path == key[0] and _BM25.get("fp") == fp and _BM25["index"] is not None:
                # Same corpus, files were merely touched: keep serving the
                # index that is already in RAM.
                _BM25["key"] = key
                return _BM25["index"]
            build_generation = _BM25.get("generation", 0)

            def _build(store_path=str(self.path), build_key=key, build_fp=fp,
                       was_sealed=sealed, build_cache=_BM25,
                       generation=build_generation, build_clock=clock) -> None:
                """Rebuild the in-RAM index from chunk text.

                Defined before the sealed/normal split so both modes share one
                implementation: a sealed index has no FTS5 table, so it must
                be able to build on the calling thread, not only in a daemon.
                """
                try:
                    conn = sqlite3.connect(
                        f"file:{quote(str(store_path).replace(os.sep, '/'), safe='/')}?mode=ro",
                        uri=True,
                    )
                    conn.row_factory = sqlite3.Row
                    try:
                        if build_clock is not None and store_generation.read_token(
                            conn, Path(store_path), "content", build_clock[1]
                        ) != build_clock:
                            raise RuntimeError("BM25 source generation changed before build")
                        # The generator inflates one document at a time, so
                        # the 300 MB of text never sits in RAM as a whole.
                        index = bm25mod.InRamBM25.build(_iter_chunk_texts(conn))
                        if build_clock is not None and store_generation.read_token(
                            conn, Path(store_path), "content", build_clock[1]
                        ) != build_clock:
                            raise RuntimeError("BM25 source generation changed during build")
                    finally:
                        conn.close()
                    index.fingerprint = build_fp
                    with _BM25_LOCK:
                        if (_BM25 is not build_cache or _BM25.get("generation", 0) != generation
                                or _BM25.get("building_fp") != build_token):
                            return
                        # The mode may have changed while the builder read a
                        # snapshot. Never publish plaintext after sealing.
                        if not was_sealed:
                            mode_conn = sqlite3.connect(
                                f"file:{quote(str(store_path).replace(os.sep, '/'), safe='/')}?mode=ro",
                                uri=True,
                            )
                            try:
                                mode = mode_conn.execute("SELECT value FROM meta WHERE key = 'sealed'").fetchone()
                                if mode and mode[0] == "1":
                                    raise RuntimeError("BM25 source sealed during build")
                                if build_clock is not None and store_generation.read_token(
                                    mode_conn, Path(store_path), "content", build_clock[1]
                                ) != build_clock:
                                    raise RuntimeError("BM25 source generation changed before publication")
                            finally:
                                mode_conn.close()
                        if not was_sealed:
                            # Normal mode keeps the two big arrays file-backed:
                            # write the sidecar, then swap the RAM copies for
                            # mmap views. Sealed mode keeps its own encrypted
                            # sidecar and the arrays in RAM.
                            try:
                                prefix = self._bm25_sidecar_prefix(build_fp)
                                index.write_memmap_sidecar(prefix)
                                np.savez(
                                    str(prefix) + ".meta.npz",
                                    ids=bm25mod._narrow(index.ids), doc_len=index.doc_len,
                                    avgdl=np.asarray([index.avgdl]),
                                    vocab_blob=np.frombuffer(index.vocab_blob, dtype=np.uint8),
                                    vocab_offsets=bm25mod._narrow(index.vocab_offsets),
                                    indptr=bm25mod._narrow(index.indptr),
                                    build_seconds=np.asarray([index.built_in]),
                                    fingerprint=np.asarray(build_fp, dtype=np.int64),
                                )
                                if build_clock is not None:
                                    # Recheck after writing: external seal or
                                    # index commit can race a plaintext save.
                                    verify_conn = sqlite3.connect(f"file:{quote(str(store_path).replace(os.sep, '/'), safe='/')}?mode=ro", uri=True)
                                    try:
                                        valid = store_generation.read_token(verify_conn, Path(store_path), "content", build_clock[1]) == build_clock
                                    finally:
                                        verify_conn.close()
                                    if not valid:
                                        for suffix in (".pos.npy", ".tfs.npy", ".meta.npz"):
                                            try:
                                                Path(str(prefix) + suffix).unlink(missing_ok=True)
                                            except OSError:
                                                pass
                                        raise RuntimeError("BM25 source changed during sidecar publication")
                                for stale in self.path.parent.glob(
                                    self.path.name + ".bm25.*.npy"
                                ):
                                    if not stale.name.startswith(prefix.name):
                                        try:
                                            stale.unlink()
                                        except OSError:
                                            pass
                                index.attach_memmap(prefix)
                            except OSError:
                                pass  # a read-only disk keeps the RAM arrays
                            if build_clock is not None:
                                verify_conn = sqlite3.connect(f"file:{quote(str(store_path).replace(os.sep, '/'), safe='/')}?mode=ro", uri=True)
                                try:
                                    valid = store_generation.read_token(verify_conn, Path(store_path), "content", build_clock[1]) == build_clock
                                finally:
                                    verify_conn.close()
                                if not valid:
                                    del index  # release any unpublished mmap before unlink (Windows)
                                    prefix = self._bm25_sidecar_prefix(build_fp)
                                    for suffix in (".pos.npy", ".tfs.npy", ".meta.npz"):
                                        try:
                                            Path(str(prefix) + suffix).unlink(missing_ok=True)
                                        except OSError:
                                            pass
                                    raise RuntimeError("BM25 source changed before cache publication")
                        with _BM25_LOCK:
                            _publish_bm25_index_locked(index)
                            _BM25["key"] = build_key
                            _BM25["source_path"] = build_key[0]
                            _BM25["fp"] = build_fp
                        if was_sealed:
                            self._write_sealed_bm25(index, build_fp)
                            # Record what the sidecar now holds. Without this the
                            # next index run compared against an older fp and
                            # rebuilt a sidecar that was already current.
                            self._remember_sealed_fp(build_fp)
                except Exception:
                    # The database went away mid-build; FTS5 stays the
                    # path. Clear the in-flight marker or this corpus
                    # state never retries — the guard compares
                    # `building_fp` against the fingerprint on every call.
                    with _BM25_LOCK:
                        if (_BM25 is build_cache and _BM25.get("generation", 0) == generation
                                and _BM25.get("building_fp") == build_token):
                            _BM25["building_fp"] = None

            if sealed:
                # Paranoid mode: the sealed sidecar decrypts in ~100 ms, so
                # load it on the calling thread instead of falling back to a
                # path that no longer exists (FTS is dropped under seal).
                # A sidecar already known to be stale for this corpus is not
                # re-opened: decrypting its header cost ~320 ms, and paying
                # that on every keystroke while the rebuild ran was worse
                # than the rebuild itself.
                if _BM25.get("stale_fp") != build_token:
                    index = self._load_sealed_bm25(fp)
                    if index is not None:
                        _publish_bm25_index_locked(index)
                        _BM25["key"] = key
                        _BM25["source_path"] = key[0]
                        _BM25["fp"] = fp
                        return index
                    _BM25["stale_fp"] = build_token
                # No usable sidecar: it is missing, torn, or written for an
                # older corpus (any watched file moving invalidates it). A
                # sealed index has no FTS to fall back on, so this rebuild is
                # the content channel - but it tokenizes every chunk, which is
                # ~85 s at 763k. Running that on the request thread is what
                # made the first search after an index change hang, so the
                # build always runs in the background and the caller waits at
                # most `budget` for it.
                #
                # The in-flight marker is the FINGERPRINT, not `key`: `key`
                # carries the file stamps, and every search writes a
                # recent-searches row, so a key-keyed guard saw a new value on
                # every query and started a fresh full rebuild each time.
                budget = BM25_QUERY_WAIT_S if wait is None else max(0.0, wait)
                if _BM25.get("building_fp") != build_token:
                    _BM25["building_fp"] = build_token
                    threading.Thread(
                        target=_build, daemon=True, name="af-bm25-build"
                    ).start()
            else:
                # Rebuild only when the corpus actually changed. The key carries
                # the file stamps, and any commit moves them - including a
                # recent-searches write, which has nothing to do with chunks.
                # Gating on the fingerprint here is what keeps one search write
                # from superseding an in-flight build every keystroke.
                # The fingerprinted memmap sidecar serves a cold server in
                # milliseconds and costs no private memory.
                side = self._load_bm25_memmap(fp)
                if side is not None:
                    _publish_bm25_index_locked(side)
                    _BM25["key"] = key
                    _BM25["source_path"] = key[0]
                    _BM25["fp"] = fp
                    return side
                if _BM25.get("building_fp") != build_token and (
                    _BM25["index"] is None or _BM25.get("fp") != fp or cache_path != key[0]
                ):
                    _BM25["building_fp"] = build_token
                    threading.Thread(
                        target=_build, daemon=True, name="af-bm25-build"
                    ).start()
                return None

        # Bounded sealed-index wait, deliberately outside the outer cache lock.
        # The builder needs that same lock to publish its result. Sleeping with
        # the outer reentrant lock held guarantees an empty first result until
        # timeout, even when the small corpus was already rebuilt.
        deadline = time.monotonic() + budget
        while True:
            with _BM25_LOCK:
                if (_BM25.get("source_path") == key[0] and _BM25.get("fp") == fp
                        and _BM25["index"] is not None):
                    _BM25["key"] = key
                    return _BM25["index"]
                if _BM25.get("building_fp") != build_token:
                    return None  # the builder gave up
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.02)

    def _advance_bm25_content_revision(self) -> None:
        # Keep the existing persisted timestamp-shaped marker, but never
        # reuse it when the wall clock repeats or moves backwards.
        if self._batch_content_revision and self.conn.in_transaction:
            # One marker write per transaction: chunk changes are only visible
            # to other connections after commit, and Store readers flush first.
            self._content_revision_dirty = True
            return
        self._content_revision_dirty = False
        self._write_content_revision()

    def _write_content_revision(self) -> None:
        self.conn.execute(
            "INSERT INTO meta(key,value) VALUES('bm25_content_revision',?) "
            "ON CONFLICT(key) DO UPDATE SET value="
            "CAST(MAX(CAST(meta.value AS INTEGER)+1,CAST(excluded.value AS INTEGER)) AS TEXT)",
            (str(time.time_ns()),),
        )

    def _flush_content_revision(self) -> None:
        if not self._content_revision_dirty:
            return
        if self.conn.in_transaction:
            self._write_content_revision()
        self._content_revision_dirty = False

    def _content_revision(self) -> str | None:
        self._flush_content_revision()
        return _meta(self.conn, "bm25_content_revision")

    def _chunks_fingerprint(self, clock: tuple | None = None) -> tuple[int, ...]:
        """(tokenizer layout, chunk count, max chunk id, content revision).

        The layout is part of the identity: a sidecar built by an older
        tokenizer has no postings for the terms the current one emits, and
        serving it would look like a ranking bug rather than a stale cache.
        """
        # Keep a single statement/read snapshot, while letting SQLite use
        # its fast B-tree count and primary-key MAX separately. Combining
        # these aggregates in one scan disables both optimizations.
        row = self.conn.execute(
            "SELECT (SELECT COUNT(*) FROM chunks), "
            "COALESCE((SELECT MAX(id) FROM chunks), 0)"
        ).fetchone()
        revision = self._content_revision()
        legacy = (int(bm25mod.BM25_LAYOUT), int(row[0]), int(row[1]), int(revision or 0))
        if clock is not None:
            return (*legacy, *store_generation.fingerprint_words(clock))
        return legacy

    def _bm25_sidecar_prefix(self, fp: tuple[int, ...]) -> Path:
        from pathlib import Path as _Path

        suffix = f"{fp[1]}x{fp[2]}x{fp[3]}"
        if len(fp) > 4:
            # Keep Windows filenames short. The complete exact fingerprint is
            # additionally stored and checked in the metadata, not trusted by hash.
            suffix += "xg" + hashlib.sha256(repr(fp).encode("ascii")).hexdigest()[:24]
        return _Path(str(self.path) + ".bm25." + suffix)

    def _load_bm25_memmap(self, fp: tuple[int, ...]):
        """Restore the mmap-backed CSR from the fingerprinted sidecar, or None."""
        prefix = self._bm25_sidecar_prefix(fp)
        if not (os.path.exists(str(prefix) + ".pos.npy")
                and os.path.exists(str(prefix) + ".tfs.npy")):
            return None
        try:
            index = bm25mod.InRamBM25.from_arrays({
                "ids": np.array([], dtype=np.int64),
                "doc_len": np.array([], dtype=np.float32),
                "avgdl": np.array([1.0]),
                "vocab_blob": np.frombuffer(b"", dtype=np.uint8),
                "vocab_offsets": np.array([0], dtype=np.int64),
                "indptr": np.array([0], dtype=np.int64),
                "flat_pos": np.array([], dtype=np.int32),
                "flat_tfs": np.array([], dtype=np.float32),
            })
            index.attach_memmap(prefix)
            # The small arrays above are placeholders; the real ones ride in
            # the fingerprinted .npz sidecar the build writes beside them.
            mapped = None
            if os.environ.get("AUTOFIND_MMAP_BM25_META", "0") == "1":
                from .bm25_meta import map_bm25_metadata

                mapped = map_bm25_metadata(str(prefix) + ".meta.npz")
            if mapped is not None:
                if (tuple(int(v) for v in mapped["fingerprint"]) != fp
                        or int(mapped["indptr"][-1]) != len(index.flat_pos)
                        or len(index.flat_pos) != len(index.flat_tfs)):
                    return None
                index.ids = mapped["ids"]
                index.doc_len = mapped["doc_len"]
                index.avgdl = float(mapped["avgdl"][0])
                index.vocab_blob = memoryview(mapped["vocab_blob"])
                index.vocab_offsets = mapped["vocab_offsets"]
                index.indptr = mapped["indptr"]
                index.built_in = float(mapped["build_seconds"][0])
            else:
                with np.load(str(prefix) + ".meta.npz", allow_pickle=False) as meta:
                    if len(fp) > 4 and ("fingerprint" not in meta.files or tuple(int(v) for v in meta["fingerprint"]) != fp):
                        return None
                    index.ids = bm25mod._narrow(meta["ids"])
                    index.doc_len = meta["doc_len"]
                    index.avgdl = float(meta["avgdl"][0])
                    index.vocab_blob = meta["vocab_blob"].tobytes()
                    index.vocab_offsets = bm25mod._narrow(meta["vocab_offsets"])
                    index.indptr = bm25mod._narrow(meta["indptr"])
                    index.built_in = float(meta["build_seconds"][0])
            index.fingerprint = fp  # type: ignore[assignment]
            if int(index.ids.shape[0]) != int(fp[1]):
                return None  # a fingerprint collision must not serve lies
            return index
        except Exception:
            return None

    def _sealed_bm25_path(self):
        from pathlib import Path as _Path

        return _Path(str(self.path) + ".bm25seal")

    def _install_bm25_locked(self, index, fp=None) -> None:
        """Caller should hold _BM25_LOCK; it is reentrant for the sealed rebuild."""
        old = _BM25.get("index")
        _publish_bm25_index_locked(index)
        # Installation can race a later commit. Do not assign today's file
        # stamps/revision to a ranker built from an earlier fingerprint; the
        # next lookup verifies the fingerprint and establishes the fast key.
        _BM25["key"] = None
        _BM25["source_path"] = str(self.path)
        _BM25["fp"] = fp if fp is not None else _BM25.get("fp")
        # A retired sealed reader owns an mmap and a file handle. Keeping it
        # after the swap held the old sidecar open (and on Windows locked the
        # temp directory that contained it) until the process exited.
        if isinstance(old, bm25mod.SealedSegmentBM25) and old is not index:
            old.close()

    def _write_sealed_bm25(self, index, fp=None) -> None:
        """Serialize the CSR and write `<db>.bm25seal`.

        AFS2 segment format: small arrays in one sealed header, postings split
        into independently sealed segments — a cold CLI decrypts its header and
        only the segments its terms touch, and a sealed server keeps the
        ciphertext file-backed instead of the whole index in private RAM.
        Called after every index run so the next cold load is fast.

        A live reader keeps the previous sidecar mapped, and Windows refuses
        to truncate or replace a mapped path — that is exactly how a UI
        reindex died at 100% with `Errno 22` on the sidecar. The cache is
        switched to the fresh RAM index first, so searches never read from a
        closed mapping, and the retired reader frees the path for an atomic
        temp-file swap inside `write_sealed_segments`.

        After the swap the cache holds the mapped reader, not the RAM index:
        the build just proved the postings can re-load from disk, and keeping
        them resident cost ~100 MiB of RSS for nothing."""
        from .bm25 import write_sealed_segments

        with _BM25_LOCK:
            retired = (
                _BM25.get("index")
                if isinstance(_BM25.get("index"), bm25mod.SealedSegmentBM25)
                else None
            )
            if retired is not None:
                self._install_bm25_locked(index, fp)
        wrote = False
        try:
            write_sealed_segments(
                self._sealed_bm25_path(), index, self._vault_or_raise(), retire=retired)
            wrote = True
        finally:
            if not wrote and retired is None:
                with _BM25_LOCK:
                    self._install_bm25_locked(index, fp)
        reader = None
        try:
            reader = bm25mod.SealedSegmentBM25.open(
                self._sealed_bm25_path(), self._vault_or_raise())
        except Exception:
            reader = None  # a broken sidecar must not break the search path
        if reader is not None:
            with _BM25_LOCK:
                self._install_bm25_locked(reader, fp)
        elif retired is None:
            with _BM25_LOCK:
                self._install_bm25_locked(index, fp)

    def _vault_or_raise(self):
        vault = vault_mod.current()
        if vault is None:
            raise vault_mod.VaultError(
                "the index is sealed but the vault key is not loaded"
            )
        return vault

    def _load_sealed_bm25(self, fp):
        path = self._sealed_bm25_path()
        if not path.exists():
            return None
        # AFS2 first: only the sealed header is decrypted at open, and the
        # postings stay file-backed until a query needs them. Fingerprints
        # are checked against the live chunk table before anything is served.
        vault = vault_mod.current()
        if vault is not None:
            segmented = bm25mod.SealedSegmentBM25.open(path, vault)
            if segmented is not None:
                if segmented.fingerprint is not None and tuple(segmented.fingerprint) != tuple(fp):
                    segmented.close()
                    return None
                return segmented
        raw = path.read_bytes()
        if vault_mod.Vault.is_sealed(raw):
            if vault is None:
                return None
            raw = vault.open_bytes(raw)
        try:
            data = np.load(io.BytesIO(raw), allow_pickle=False)
            index = bm25mod.InRamBM25.from_arrays(
                {name: data[name] for name in data.files}
            )
        except Exception:
            # A legacy sidecar can carry object arrays, which numpy 2 refuses
            # without allow_pickle. It is only a cache: rebuild from chunks
            # instead of turning every query into HTTP 500.
            return None
        if index.fingerprint is not None and tuple(index.fingerprint) != tuple(fp):
            return None  # the corpus moved since it was sealed
        return index

    def _sidecar_matches(self, fp) -> bool:
        """True when the sidecar on disk was written for this corpus."""
        if not self._sealed_bm25_path().exists():
            return False
        stored = _meta(self.conn, "bm25_sealed_fp")
        if not stored:
            return False
        try:
            return tuple(int(v) for v in json.loads(stored)) == tuple(int(v) for v in fp)
        except (TypeError, ValueError):
            return False

    def _remember_sealed_fp(self, fp) -> None:
        payload = json.dumps([int(v) for v in fp])
        # A background builder can outlive its initiating Store. Never write
        # the receipt through that connection: a failed read-only DML starts
        # a transaction on SQLite, and a writable caller may meanwhile have
        # begun unrelated work which this receipt must not commit. The small
        # independent, existing-only connection cannot resurrect an erased DB.
        try:
            uri = f"file:{quote(self.path.as_posix(), safe='/')}?mode=rw"
            writer = sqlite3.connect(uri, uri=True, timeout=5.0)
            try:
                if _meta(writer, "bm25_sealed_fp") != payload:
                    _set_meta(writer, "bm25_sealed_fp", payload)
                    writer.commit()
            finally:
                writer.close()
        except sqlite3.Error:
            pass  # a truly read-only disk or busy writer: sidecar stays valid

    def reseal_bm25(self) -> bool:
        """Rebuild the in-RAM BM25 and save the sidecar. Under seal the
        sidecar is encrypted; in normal mode it is plaintext. Called after
        every index run so the next cold CLI load is ~100 ms.

        Returns True when it rebuilt. The sidecar records its corpus
        fingerprint in the database meta: an unchanged corpus skips the
        rebuild entirely, which measured 85.2s of tokenization against 1.7s
        of sealing — the skip is the whole win on no-change reindexes."""
        fp = self._chunks_fingerprint()
        if self._sidecar_matches(fp):
            return False
        index = bm25mod.InRamBM25.build(_iter_chunk_texts(self.conn))
        index.fingerprint = fp  # type: ignore[assignment]
        self._write_sealed_bm25(index, fp)
        self._remember_sealed_fp(fp)
        return True

    def _vault_maintenance_rows(self, table: str, columns: str) -> Iterable[sqlite3.Row]:
        """Fetch one payload at a time under the maintenance writer snapshot."""
        if os.environ.get("AUTOFIND_BOUNDED_VAULT_MAINTENANCE", "0") != "1":
            return self.conn.execute(f"SELECT {columns} FROM {table}").fetchall()

        def stream() -> Iterator[sqlite3.Row]:
            # Callers use fixed internal table/column names. Fetch only rowid
            # pages before processing: updating with a live scan cursor has
            # undefined visibility, and large BLOBs must not fill a whole page.
            last_id: int | None = None
            while True:
                if last_id is None:
                    rows = self.conn.execute(f"SELECT rowid FROM {table} ORDER BY rowid LIMIT 256").fetchall()
                else:
                    rows = self.conn.execute(f"SELECT rowid FROM {table} WHERE rowid>? ORDER BY rowid LIMIT 256",
                                             (last_id,)).fetchall()
                if not rows:
                    break
                last_id = int(rows[-1][0])
                for key in rows:
                    row = self.conn.execute(f"SELECT {columns} FROM {table} WHERE rowid=?", (key[0],)).fetchone()
                    if row is None:
                        raise RuntimeError("vault maintenance row vanished inside writer snapshot")
                    yield row

        return stream()

    @contextmanager
    def _vault_maintenance_resources(self) -> Iterator[None]:
        # Maintenance rewrites the whole database and then VACUUMs it. The
        # normal writer mmap and pager cache can retain both old and new pages.
        # Bound only this mode; random-access queries keep ordinary settings.
        if (os.environ.get("AUTOFIND_BOUNDED_VAULT_MAINTENANCE", "0") != "1"
                or self.conn.in_transaction):
            yield
            return
        row = self.conn.execute("PRAGMA mmap_size").fetchone()
        original = int(row[0]) if row is not None else 0
        cache = int(self.conn.execute("PRAGMA cache_size").fetchone()[0])
        page_size = int(self.conn.execute("PRAGMA page_size").fetchone()[0])
        cache_bytes = -cache * 1024 if cache < 0 else cache * page_size
        shrink_cache = cache_bytes > 4 * 1024 * 1024
        try:
            if original:
                self.conn.execute("PRAGMA mmap_size=0")
            if shrink_cache:
                self.conn.execute("PRAGMA cache_size=-4096")
            yield
        except BaseException:
            # No transaction was active on entry, so release any unfinished
            # maintenance write before restoring resources or returning error.
            if self.conn.in_transaction:
                self.rollback()
            raise
        finally:
            if shrink_cache:
                self.conn.execute(f"PRAGMA cache_size={cache}")
            if original:
                self.conn.execute(f"PRAGMA mmap_size={original}")

    @contextmanager
    def _vault_transition(self) -> Iterator[None]:
        """Retire caches and roll back only an unfinished logical transition."""
        with _BM25_LOCK, packed_content.LOCK:
            clear_bm25_cache()
            clear_text_caches()
            try:
                with self._vault_maintenance_resources():
                    yield
            except BaseException:
                if self.conn.in_transaction:
                    self.rollback()
                # A failed post-commit VACUUM/reseal cannot undo the already
                # committed mode. Cached mode flags are published at commit.
                clear_bm25_cache()
                raise
            finally:
                # The FTS/BM25 rebuild can itself decode content blocks.
                clear_text_caches()

    def seal_index(self, progress=None) -> None:
        """Encrypt content and prevent detached BM25 builders publishing plaintext."""
        with self._vault_transition():
            self._seal_index_locked(progress)

    def _seal_index_locked(self, progress=None) -> None:
        """Encrypt every content blob at rest and drop FTS from disk."""
        vault = vault_mod.current()
        if vault is None:
            raise vault_mod.VaultError("no vault installed; call vault.enable() first")
        # Do not mark the database sealed if a locked plaintext sidecar cannot
        # actually be removed. Remove caches before changing persisted mode.
        self._evict_name_sidecars(strict=True)
        for pattern in (self.path.name + ".bm25.*.pos.npy",
                        self.path.name + ".bm25.*.tfs.npy",
                        self.path.name + ".bm25.*.meta.npz"):
            for stale in self.path.parent.glob(pattern):
                stale.unlink(missing_ok=True)

        def _tick(done, total, stage):
            if progress:
                progress(done, total, stage)

        # One unit of work is reserved for the reseal: the bar must not read
        # 100% while the search index (BM25) is still being re-encrypted -
        # that rebuild is part of the job, not an afterthought.
        reseal_weight = 1
        if (os.environ.get("AUTOFIND_BOUNDED_VAULT_MAINTENANCE", "0") == "1"
                and not self.conn.in_transaction):
            # Keep the maintenance row set stable across bounded payload reads.
            self.conn.execute("BEGIN IMMEDIATE")
        rows_total = (
            self.conn.execute("SELECT COUNT(*) FROM file_texts").fetchone()[0]
            + self.conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
            + self.conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
        )
        total = rows_total + reseal_weight
        done = 0
        rows = self._vault_maintenance_rows("file_texts", "hash, data")
        for row in rows:
            done += 1
            _tick(done, total, "seal")
            if vault.is_sealed(row["data"]):
                continue
            self.conn.execute(
                "UPDATE file_texts SET data = ? WHERE hash = ?",
                (vault.seal(row["data"]), row["hash"]),
            )
        has_boxes = any(
            column["name"] == "ocr_boxes"
            for column in self.conn.execute("PRAGMA table_info(images)").fetchall()
        )
        rows = self._vault_maintenance_rows("images", "id, ocr_text, thumb" + (", ocr_boxes" if has_boxes else ""))
        for row in rows:
            done += 1
            _tick(done, total, "seal")
            sets: list[str] = []
            vals: list[object] = []
            if has_boxes and row["ocr_boxes"] and not vault.is_sealed(row["ocr_boxes"]):
                sets.append("ocr_boxes = ?")
                boxes = row["ocr_boxes"]
                vals.append(vault.seal(boxes.encode("utf-8") if isinstance(boxes, str) else bytes(boxes)))
            ocr = row["ocr_text"]
            # SQLite TEXT is plaintext even if its first four characters
            # happen to spell the sealed BLOB marker.
            if ocr and not (isinstance(ocr, (bytes, bytearray)) and vault.is_sealed(ocr)):
                sets.append("ocr_text = ?")
                vals.append(vault.seal(ocr.encode("utf-8") if isinstance(ocr, str) else bytes(ocr)))
            thumb = row["thumb"]
            if thumb and not vault.is_sealed(thumb):
                sets.append("thumb = ?")
                vals.append(vault.seal(thumb))
            if sets:
                vals.append(int(row["id"]))
                self.conn.execute(
                    "UPDATE images SET " + ", ".join(sets) + " WHERE id = ?", vals
                )
        rows = self._vault_maintenance_rows("symbols", "rowid AS _rid, text")
        for row in rows:
            done += 1
            _tick(done, total, "seal")
            text = row["text"]
            if isinstance(text, bytes) and vault.is_sealed(text):
                continue
            self.conn.execute(
                "UPDATE symbols SET text = ? WHERE rowid = ?",
                (vault.seal(text.encode("utf-8")), int(row["_rid"])),
            )
        # Ciphertext, mode and removal of the plaintext vocabulary must
        # become visible in the SAME commit. A failed DROP must never leave
        # the persisted index advertising sealed mode with live FTS postings.
        _set_meta(self.conn, "sealed", "1")
        vocab = self.conn.execute(
            "SELECT type FROM sqlite_master WHERE name='chunks_vocab'"
        ).fetchone()
        if vocab is not None and vocab[0] == "view":
            self.conn.execute("DROP VIEW chunks_vocab")
        else:
            self.conn.execute("DROP TABLE IF EXISTS chunks_vocab")
        self.conn.execute("DROP TABLE IF EXISTS chunks_fts")
        # Fail before committing if a plaintext companion cannot be removed.
        # The post-VACUUM recheck below still catches an external publisher.
        self._evict_name_sidecars(strict=True)
        self._commit_transaction()
        self._sealed = True
        self._pending_fts_rows.clear()  # no plaintext postings remain pending
        _tick(rows_total, total, "reseal")
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.conn.execute("VACUUM")
        self._commit_transaction()
        # The nameindex sidecar is every file name and full path in plaintext:
        # sealing the index but keeping the sidecar would defeat the promise.
        # It is a cache — the name index rebuilds from the (sealed) database.
        self._evict_name_sidecars(strict=True)
        self.reseal_bm25()
        # The search index is re-encrypted: only now the job reads 100%.
        _tick(total, total, "reseal")

    def _evict_name_sidecars(self, strict: bool = False) -> None:
        """Delete every nameindex sidecar file for this database."""
        from .nameindex import NAME_CACHE
        NAME_CACHE.clear()
        base = Path(str(self.path) + ".nameidx")
        for path in [base, *base.parent.glob(base.name + ".*.bin")]:
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                if strict:
                    raise  # a sealed index must not retain plaintext sidecars

    def unseal_index(self, progress=None) -> None:
        """Decrypt everything back and rebuild FTS (paranoid mode off)."""
        with self._vault_transition():
            self._unseal_index_locked(progress)

    def _unseal_index_locked(self, progress=None) -> None:
        vault = vault_mod.current()
        if vault is None:
            raise vault_mod.VaultError("no vault installed; the sealed index cannot be read")

        def _tick(done, total, stage):
            if progress:
                progress(done, total, stage)

        fts_weight = 1
        if (os.environ.get("AUTOFIND_BOUNDED_VAULT_MAINTENANCE", "0") == "1"
                and not self.conn.in_transaction):
            # Keep the maintenance row set stable across bounded payload reads.
            self.conn.execute("BEGIN IMMEDIATE")
        rows_total = (
            self.conn.execute("SELECT COUNT(*) FROM file_texts").fetchone()[0]
            + self.conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
            + self.conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
        )
        total = rows_total + fts_weight
        done = 0
        rows = self._vault_maintenance_rows("file_texts", "hash, data")
        for row in rows:
            done += 1
            _tick(done, total, "unseal")
            data = row["data"]
            if vault.is_sealed(data):
                self.conn.execute(
                    "UPDATE file_texts SET data = ? WHERE hash = ?",
                    (vault.open_bytes(data), row["hash"]),
                )
        has_boxes = any(
            column["name"] == "ocr_boxes"
            for column in self.conn.execute("PRAGMA table_info(images)").fetchall()
        )
        rows = self._vault_maintenance_rows("images", "id, ocr_text, thumb" + (", ocr_boxes" if has_boxes else ""))
        for row in rows:
            done += 1
            _tick(done, total, "unseal")
            sets: list[str] = []
            vals: list[object] = []
            if has_boxes and vault.is_sealed(row["ocr_boxes"]):
                sets.append("ocr_boxes = ?")
                vals.append(self._unseal_text(row["ocr_boxes"]))
            ocr = row["ocr_text"]
            if isinstance(ocr, (bytes, bytearray)) and vault.is_sealed(ocr):
                sets.append("ocr_text = ?")
                vals.append(vault.open_bytes(bytes(ocr)).decode("utf-8", "replace"))
            thumb = row["thumb"]
            if thumb and vault.is_sealed(thumb):
                sets.append("thumb = ?")
                vals.append(vault.open_bytes(bytes(thumb)))
            if sets:
                vals.append(int(row["id"]))
                self.conn.execute(
                    "UPDATE images SET " + ", ".join(sets) + " WHERE id = ?", vals
                )
        rows = self._vault_maintenance_rows("symbols", "rowid AS _rid, text")
        for row in rows:
            done += 1
            _tick(done, total, "unseal")
            text = row["text"]
            if isinstance(text, (bytes, bytearray)) and vault.is_sealed(text):
                self.conn.execute(
                    "UPDATE symbols SET text = ? WHERE rowid = ?",
                    (vault.open_bytes(bytes(text)).decode("utf-8", "replace"), int(row["_rid"])),
                )
        # Decrypted bodies and the rebuilt FTS must likewise commit together.
        # A failed rebuild leaves the old ciphertext and sealed mode intact.
        _set_meta(self.conn, "sealed", "0")
        _tick(rows_total, total, "fts")
        _rebuild_fts(self.conn)
        fts_delete = self._meta_flag("fts_delete", True)
        self._commit_transaction()
        self._sealed = False
        self._fts_delete = fts_delete
        _tick(total, total, "fts")
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.conn.execute("VACUUM")
        self._commit_transaction()

    def bm25(self, match_query: str, limit: int) -> list[tuple[int, float]]:
        self._flush_pending_fts()
        try:
            rows = self.conn.execute(
                "SELECT rowid AS id, bm25(chunks_fts) AS score FROM chunks_fts "
                "WHERE chunks_fts MATCH ? ORDER BY score LIMIT ?",
                (match_query, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [(int(row["id"]), float(row["score"])) for row in rows]

    def scoped_chunk_ids(self, file_ids: set[int], limit: int = 250_000) -> list[int] | None:
        """Map a bounded scope to chunks; None means use the normal retrieval path."""
        chunks: list[int] = []
        ids = sorted(file_ids)
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            marks = ",".join("?" for _ in batch)
            try:
                # This projection is a single INTEGER PRIMARY KEY. Avoid
                # constructing a named sqlite3.Row for every chunk in a large
                # selected folder; retain the exact SQL order and cap.
                cursor = self.conn.cursor()
                cursor.row_factory = None
                rows = cursor.execute(
                    f"SELECT id FROM chunks WHERE file_id IN ({marks}) LIMIT ?", (*batch, limit - len(chunks) + 1),
                )
                chunks.extend(row[0] for row in rows)
            except sqlite3.OperationalError:
                return None
            if len(chunks) > limit:
                return None
        return chunks

    def bm25_scoped(self, match_query: str, limit: int, file_ids: set[int]) -> list[tuple[int, float]]:
        """FTS ranks within the scoped rows before LIMIT, with global BM25 statistics."""
        self._flush_pending_fts()
        hits: list[tuple[int, float]] = []
        ids = sorted(file_ids)
        # Short nearby file scopes often occupy a much smaller FTS rowid range.
        # Use the existing chunk-file index to fetch each file's endpoints in
        # the same SQLite statement. The MATCH rank remains global and the
        # canonical file-id predicate still confirms every admitted chunk.
        if (not self.sealed and limit > 0 and 0 < len(ids) <= 64
                and all(type(fid) is int for fid in ids)
                and ids[-1] - ids[0] <= max(512, len(ids) * 8)):
            try:
                values = ",".join("(?)" for _ in ids)
                rows = self.conn.execute(
                    f"WITH scoped(fid) AS (VALUES {values}), bounds AS ("
                    "SELECT min((SELECT min(id) FROM chunks WHERE file_id=s.fid)) lo, "
                    "max((SELECT max(id) FROM chunks WHERE file_id=s.fid)) hi FROM scoped s) "
                    "SELECT f.rowid AS id, bm25(chunks_fts) AS score "
                    "FROM bounds CROSS JOIN chunks_fts f CROSS JOIN chunks c "
                    "WHERE chunks_fts MATCH ? AND f.rowid>=bounds.lo AND f.rowid<=bounds.hi "
                    "AND c.id=f.rowid AND c.file_id IN (SELECT fid FROM scoped) "
                    "ORDER BY score, id LIMIT ?", (*ids, match_query, limit),
                )
                return [(int(row[0]), float(row[1])) for row in rows]
            except sqlite3.OperationalError:
                pass  # retain the established FTS query on unsupported SQLite
        # Each batch scans the same global FTS postings. Use one bounded
        # batch for the usual <=2,000-file cold scope when SQLite supports
        # enough parameters; global BM25 statistics and (score,id) ties
        # are identical to the merged top-k from the 500-file batches.
        batch_size = 2000 if (
            len(ids) > 500
            and self.conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) >= min(len(ids), 2000) + 2
        ) else 500
        try:
            for start in range(0, len(ids), batch_size):
                batch = ids[start:start + batch_size]
                marks = ",".join("?" for _ in batch)
                rows = self.conn.execute(
                    "SELECT f.rowid AS id, bm25(chunks_fts) AS score FROM chunks_fts f "
                    "CROSS JOIN chunks c WHERE chunks_fts MATCH ? AND c.id=f.rowid "
                    f"AND c.file_id IN ({marks}) ORDER BY score, id LIMIT ?",
                    (match_query, *batch, limit),
                )
                hits.extend((int(row[0]), float(row[1])) for row in rows)
            return sorted(hits, key=lambda hit: (hit[1], hit[0]))[:limit]
        except sqlite3.OperationalError:
            return []

    def bm25_typo(self, text: str, limit: int) -> list[tuple[int, float]]:
        """The typo channel, with no index of its own.

        The old tier was a second full copy of the corpus tokenized as
        3-grams — 778 MB here — and it only ever ran when the exact channels
        came back nearly empty. `chunks_vocab` is a view over the term
        dictionary the FTS index already keeps, so a misspelled term can be
        matched to the real one and re-queried for the price of one scan.
        """
        self._flush_pending_fts()
        if self.sealed:
            with self._typo_lock:
                self._typo_corrections.clear()
                self._typo_stamp = None
            # chunks_vocab rides chunks_fts, which paranoid mode drops from
            # disk; the in-RAM BM25 prefix scan covers near-terms instead.
            return []
        terms = [token for token in bm25mod.TOKEN_RE.findall(text) if len(token) >= 4]
        corrected = []
        for term in terms:
            fixed = self._correct_term(term.lower())
            if fixed:
                corrected.append(fixed)
        if not corrected:
            return []
        query = " OR ".join(f'"{term}"*' for term in corrected if '"' not in term)
        return self.bm25(query, limit) if query else []

    def _has_fts_match(self, match_query: str) -> bool:
        """Existence-only FTS probe; do not score/sort every matching chunk."""
        self._flush_pending_fts()
        try:
            row = self.conn.execute(
                "SELECT 1 FROM chunks_fts WHERE chunks_fts MATCH ? LIMIT 1",
                (match_query,),
            ).fetchone()
        except sqlite3.OperationalError:
            return False
        return row is not None

    def did_you_mean(self, text: str) -> str | None:
        """A corrected version of `text`, or None when every term is known.

        Used for the zero-result screen: "did you mean ..." comes from the
        same vocabulary the typo channel fixes with, so the suggestion is a
        query that can actually match."""
        terms = bm25mod.TOKEN_RE.findall(text)
        if not terms:
            return None
        changed = False
        out = []
        for term in terms:
            if len(term) >= 4 and not self._has_fts_match(f'"{term}"'):
                fixed = self._correct_term(term.lower())
                if fixed and fixed != term.lower():
                    out.append(fixed)
                    changed = True
                    continue
            out.append(term)
        if not changed:
            return None
        return " ".join(out)

    def _typo_data_version(self) -> int | None:
        # Distinct statement text avoids sharing a cached prepared PRAGMA
        # with the concurrent fuzzy worker's name-cache generation probe.
        try:
            row = self.conn.execute("PRAGMA data_version -- typo cache").fetchone()
            return int(row[0]) if row is not None else None
        except (sqlite3.Error, TypeError, ValueError):
            return None

    def _typo_cache_token(self) -> tuple | None:
        """Prove the vocabulary belongs to this unsealed committed reader."""
        if not self.readonly or self.conn.in_transaction or vault_mod.current() is not None:
            return None
        try:
            version = self._typo_data_version()
            identity = packed_content.identity(self.path)
            if version is None or identity is None or identity != self._packed_file_identity:
                return None
            sealed = self.conn.execute(
                "SELECT COALESCE((SELECT value FROM meta WHERE key='sealed'),'0') /* typo cache */"
            ).fetchone()
            if sealed is None or sealed[0] != "0":
                return None
            schema = self.conn.execute("PRAGMA schema_version -- typo cache").fetchone()[0]
            if (self._typo_data_version() != version
                    or packed_content.identity(self.path) != identity
                    or self.conn.in_transaction or vault_mod.current() is not None):
                return None
            return identity, version, schema
        except (sqlite3.Error, OSError, TypeError, ValueError):
            return None

    def _correct_term(self, term: str) -> str | None:
        """The closest vocabulary term, caching only expensive committed scans."""
        if len(term) < 4 or not term[:2].isalpha():
            return None
        with self._typo_lock:
            eligible = (self.readonly and not self.conn.in_transaction
                        and vault_mod.current() is None and len(term) <= _TYPO_CACHE_TERM_CHARS)
            if not eligible:
                self._typo_corrections.clear()
                self._typo_stamp = None
            if eligible and term in self._typo_corrections:
                token = self._typo_cache_token()
                if token is not None and token == self._typo_stamp:
                    value = self._typo_corrections[term]
                    self._typo_corrections.move_to_end(term)
                    return value
                self._typo_corrections.clear()
                self._typo_stamp = None

            # Capture a cheap version before reading. Run the full proof
            # only when the scan is expensive enough to cache.
            version = self._typo_data_version() if eligible else None
            try:
                result, scanned = self._scan_correction(term)
            except sqlite3.Error:
                return None  # a transient SQL failure must never become cached
            if version is not None and scanned >= _TYPO_CACHE_MIN_ROWS:
                token = self._typo_cache_token()
                if token is not None and token[1] == version:
                    if token != self._typo_stamp:
                        self._typo_corrections.clear()
                        self._typo_stamp = token
                    self._typo_corrections[term] = result
                    self._typo_corrections.move_to_end(term)
                    while len(self._typo_corrections) > _TYPO_CACHE_TERMS:
                        self._typo_corrections.popitem(last=False)
            return result

    def _scan_correction(self, term: str) -> tuple[str | None, int]:
        """Canonical 4000-term prefix scorer; also report its scan size."""
        prefix = term[:2]
        rows = self.conn.execute(
            "SELECT term FROM chunks_vocab WHERE term >= ? AND term < ? LIMIT 4000",
            (prefix, prefix + "\U0010ffff"),
        ).fetchall()
        if not rows:
            return None, 0
        # A known term anywhere in this exact bounded vocabulary window
        # suppresses corrections, regardless of earlier candidate ratios.
        # Inspect the rows already fetched before spending CPU on a dense
        # prefix. Do not query beyond LIMIT 4000 or change its tie order.
        if len(rows) >= 128 and any(str(row["term"]) == term for row in rows):
            return None, len(rows)
        import difflib

        best: tuple[float, str] | None = None
        term_count = Counter(term)
        for row in rows:
            candidate = str(row["term"])
            if candidate == term:
                return None, len(rows)
            if abs(len(candidate) - len(term)) > 2 or not candidate.isalpha():
                continue
            # SequenceMatcher cannot match more characters than the multiset
            # intersection, even before accounting for order. Reject only
            # candidates that provably cannot reach the existing cutoff or
            # beat the incumbent; preserve the exact scorer and tie ordering.
            shared = sum(min(count, candidate.count(char)) for char, count in term_count.items())
            upper = 2.0 * shared / (len(term) + len(candidate))
            if upper < 0.8 or (best is not None and upper <= best[0]):
                continue
            ratio = difflib.SequenceMatcher(None, term, candidate).ratio()
            if ratio >= 0.8 and (best is None or ratio > best[0]):
                best = (ratio, candidate)
        return (best[1] if best else None), len(rows)

    def packed_index(self) -> tuple[np.ndarray, np.ndarray]:
        """Every file's packed sign bits as one (rows, bytes) uint8 array,
        shared process-wide. `knn` scores these rows through per-byte lookup
        tables, so the ±1 float32 matrix (154 MB at 100k files) never needs
        to exist in RAM."""
        key = self._file_vector_cache_token()
        if key is not None:
            ids, bits, _ = file_vector_store.load_file_vectors(
                self.conn, key, self.dim, verify=self._file_vector_cache_token
            )
            return ids, bits
        if self.cache is not None:
            return self.cache.get(self)
        return self._load_vectors()

    def _file_vector_cache_token(self) -> tuple | None:
        if self.readonly and vault_mod.current() is None:
            token = self.generation_token("vectors")
            if token is not None and not token[4]:
                return ("filevec-clock", self.dim, token)
        return self._file_vector_revision_key()

    def _file_vector_revision_key(self) -> tuple | None:
        # Only read-only connections may share a committed vector generation.
        # A writable Store could expose an uncommitted or rolled-back revision.
        if (not self.readonly or not file_vector_store.revision_enabled()
                or self.conn.in_transaction or vault_mod.current() is not None):
            return None
        file_id = packed_content.identity(self.path)
        if file_id is None or not file_id[-1] or file_id != self._packed_file_identity:
            return None
        token = file_vector_store.revision_token(self.conn)
        if token is None or vault_mod.current() is not None or packed_content.identity(self.path) != file_id:
            return None
        return ("filevec-revision", str(self.path), file_id, self.dim, *token)

    @property
    def vector_backend(self) -> str:
        return self._vec_backend

    @property
    def vector_is_file_level(self) -> bool:
        """True when `knn` returns file ids instead of chunk ids."""
        return self._vec_backend == "filebin"

    def _legacy_file_vector_token(self) -> tuple | None:
        """Connection-local committed fallback when no vector clock exists."""
        if not self.readonly or self.conn.in_transaction:
            return None
        try:
            file_id = packed_content.identity(self.path)
            if file_id is None or not file_id[-1] or file_id != self._packed_file_identity:
                return None
            version = self.conn.execute("PRAGMA data_version").fetchone()[0]
            if packed_content.identity(self.path) != file_id:
                return None
            return ("filevec-reader", file_id, self._read_cache_nonce, self.dim, version, self._vec_gen)
        except (sqlite3.Error, OSError, TypeError, IndexError):
            return None

    def _load_vectors(self) -> tuple[np.ndarray, np.ndarray]:
        key = self._legacy_file_vector_token()
        ids, bits, loaded = file_vector_store.load_file_vectors(
            self.conn, key, self.dim, verify=self._legacy_file_vector_token,
        )
        if loaded:
            self._vec_key = key
        return ids, bits
    def knn(self, query_vector: np.ndarray, limit: int) -> list[tuple[int, float]]:
        """Nearest files to a query vector.

        Stored rows are ±1 sign patterns packed 48 bytes per file; the score
        is the same asymmetric dot the float32 matrix computed, assembled from
        per-byte lookup tables — the matrix itself never exists in RAM."""
        ids, bits = self.packed_index()
        if not len(ids) or bits.size == 0:
            return []
        if bits.shape[1] * 8 < int(query_vector.shape[0]):
            return []
        scores = filevec.lut_scores(bits, query_vector)
        take = min(limit, len(ids))
        # These scores belong only to this request. Negate them in place so
        # argpartition receives the exact same keys without a second full array.
        np.negative(scores, out=scores)
        top = np.argpartition(scores, take - 1)[:take]
        top = top[np.argsort(scores[top])]
        return [(int(ids[i]), float(-scores[i])) for i in top]

    def pack(self):
        """The memory-mapped matrix, shared process-wide and kept open.

        Freshness is decided by file stamps in the pack cache; the (rows, max
        id) key is only counted when a stamp actually moved. Before the cache
        every query paid a `SELECT COUNT(*)` over the vectors table plus an
        mmap teardown in `close()` — profiled at ~70 ms of a 110 ms query. The
        returned pack is checked out: `close()` releases it, and until then the
        cache will not unmap it under us.

        The previous checkout is released before the acquire: if this very pack
        has to be rebuilt right now, a mapping we still hold would block the
        file rewrite on Windows and the rebuild would silently serve the stale
        file.
        """
        if self._checkout is not None:
            vecstore.PACKS.release(self.path, self._checkout)
            self._checkout = None
        pack = vecstore.PACKS.acquire(self.path, self.dim, self.conn)
        self._checkout = pack
        return pack

    def release_pack(self) -> None:
        """Give the pack checkout back early.

        A resident reader keeps its checkout only while it is actively
        searching; holding it forever would turn the pack into an unclosable
        zombie at rebuild time and block the file replacement on Windows.
        """
        if self._checkout is not None:
            vecstore.PACKS.release(self.path, self._checkout)
            self._checkout = None

    def _close_pack(self) -> None:
        # The pack is shared by every Store on this database, so nothing is
        # unmapped here; dropping the cache entry just forces the next `pack()`
        # to revalidate against the table.
        vecstore.PACKS.drop(self.path)
        if self._checkout is not None:
            vecstore.PACKS.release(self.path, self._checkout)
            self._checkout = None

    def rebuild_pack(self):
        """Refresh the pack after an index run. Incremental: new vectors land
        in the delta layer and the base file is left alone; deleted chunk rows
        (bumped `vector_epoch`) or a delta past its cap fall back to the full
        rebuild. Called at the end of a run so the first search does not pay
        for it. The Store's own checkout comes through the standard `acquire`
        path — `release` must never see a pack that no `acquire` balanced."""
        vecstore.PACKS.refresh(self.path, self.conn, self.dim)
        return self.pack()

    def image_index(self, dim: int | None = None, *,
                    required_image_id: int | None = None) -> tuple[np.ndarray, np.ndarray]:
        return image_vector_ops.image_index(self.conn, dim, required_image_id=required_image_id)

    def knn_images(self, query_vector: np.ndarray, limit: int) -> list[tuple[int, float]]:
        if self._image_vec_backend == "sqlite-vec":
            table = _image_vec_table(int(query_vector.shape[0]))
            try:
                rows = self.conn.execute(
                    f"SELECT image_id, distance FROM {table} WHERE embedding MATCH ? AND k = ?",
                    (vecstore.serialize(query_vector), max(1, int(limit))),
                ).fetchall()
            except sqlite3.Error:
                rows = []
            if rows:
                return [
                    (int(row[0]), 1.0 - float(row[1])) for row in rows
                ][:limit]
        # The blob table stays the source of truth and the fallback for readers
        # opened without the extension (or with a vec table of another width).
        return image_vector_ops.search_blob_vectors(self.conn, query_vector, limit)

    def _stream_chunk_snippets(self, rows: Iterable[sqlite3.Row], out: dict[int, dict]) -> None:
        """Fill existing result rows without retaining every document BLOB."""
        grouped: dict[bytes | str, list[sqlite3.Row]] = {}
        for row in rows:
            digest = row["text_hash"]
            if not digest:
                continue
            grouped.setdefault(digest, []).append(row)
        wanted = list(grouped)
        for start in range(0, len(wanted), 200):
            block = wanted[start:start + 200]
            cursor = self.conn.execute(
                "SELECT hash,raw_len,block_size,offsets,data FROM file_texts "
                f"WHERE hash IN ({','.join('?' * len(block))})", block,
            )
            try:
                for stored in cursor:
                    for row in grouped.get(stored["hash"], []):
                        lo = int(row["start"])
                        hi = lo + int(row["len"])
                        out[int(row["id"])]["text"] = _row_slice(stored, lo, hi)
            finally:
                # In particular, a missing vault key must not retain an
                # unfinished read cursor and hold a WAL snapshot open.
                cursor.close()

    def chunk_rows(
        self, ids: Iterable[int], *, include_text: bool = True, first_per_file: bool = False,
        skip_file_ids: Collection[int] | None = None,
    ) -> dict[int, dict]:
        """Chunk metadata plus its text slice, keyed by chunk id.

        The text is cut from the file's stored blocks: a chunk is ~1 200 chars
        inside a 16 384-char block, so a query inflates one block per hit
        instead of the whole document. Ranked callers can keep only the first
        requested chunk of each file, before decoding any of its text.
        Across ranked batches, skip files already represented by a better
        earlier chunk before fetching/decompressing their stored document.
        """
        ids = list(ids)
        if not ids:
            return {}
        rows = None
        if first_per_file and len(ids) >= 256:
            # JSON table carries the exact incoming rank in its array key;
            # SQLite's documented bare-column MIN rule selects c.id from
            # the unique minimum rank of each file.
            try:
                params: tuple[str, ...] = (json.dumps([int(chunk_id) for chunk_id in ids], separators=(",", ":")),)
                excluded = ""
                # A relatively small previously represented file set is
                # typical of repeated chunks from a few long documents.
                # Filter it before the GROUP BY and metadata join, rather
                # than transferring rows just to discard them. Unique-file
                # corpora (one new file per chunk) keep the old SQL path.
                if skip_file_ids and 64 <= len(skip_file_ids) < min(len(ids), 8192):
                    skipped = [
                        fid for fid in skip_file_ids
                        if type(fid) is int and -(1 << 63) <= fid < (1 << 63)
                    ]
                    if skipped:
                        excluded = "WHERE c.file_id NOT IN (SELECT value FROM json_each(?)) "
                        params += (json.dumps(skipped, separators=(",", ":")),)
                rows = self.conn.execute(
                    "WITH chosen AS ("
                    "SELECT c.id, min(CAST(j.key AS INTEGER)) AS rank "
                    "FROM json_each(?) j JOIN chunks c ON c.id=j.value "
                    + excluded
                    + "GROUP BY c.file_id) "
                    "SELECT c.id,c.ord,c.start,c.len,f.id AS file_id,f.path,f.kind,f.size,f.mtime,f.text_hash "
                    "FROM chosen JOIN chunks c ON c.id=chosen.id JOIN files f ON f.id=c.file_id",
                    params,
                ).fetchall()
            except sqlite3.OperationalError:
                rows = None
        if rows is None:
            placeholders = ",".join("?" * len(ids))
            rows = self.conn.execute(
                f"SELECT c.id, c.ord, c.start, c.len, f.id AS file_id, f.path, f.kind, "
                f"f.size, f.mtime, f.text_hash "
                f"FROM chunks c JOIN files f ON f.id = c.file_id WHERE c.id IN ({placeholders})",
                ids,
            ).fetchall()
            if first_per_file and len(rows) > 1 and len({row["file_id"] for row in rows}) < len(rows):
                by_id = {row["id"]: row for row in rows}
                seen = set()
                rows = []
                for chunk_id in ids:
                    row = by_id.get(chunk_id)
                    if row is not None and row["file_id"] not in seen:
                        seen.add(row["file_id"])
                        rows.append(row)
        if skip_file_ids:
            rows = [row for row in rows if int(row["file_id"]) not in skip_file_ids]
        stream_text = include_text and os.environ.get("AUTOFIND_STREAM_CHUNK_SNIPPETS", "0") == "1"
        texts = self.text_rows({row["text_hash"] for row in rows}) if include_text and not stream_text else {}
        out: dict[int, dict] = {}
        for row in rows:
            stored = texts.get(row["text_hash"] or "")
            start = int(row["start"])
            out[int(row["id"])] = {
                "id": int(row["id"]),
                "ord": int(row["ord"]),
                "file_id": int(row["file_id"]),
                "path": row["path"],
                "kind": row["kind"],
                "size": int(row["size"]),
                "mtime": float(row["mtime"]),
            }
            if include_text:
                out[int(row["id"])]["text"] = (
                    _row_slice(stored, start, start + int(row["len"])) if stored else ""
                )
        if stream_text:
            self._stream_chunk_snippets(rows, out)
        return out

    # ------------------------------------------------------- fuzzy / listing

    def fuzzy_candidates(self, mask: int, limit: int) -> list[sqlite3.Row]:
        """Files whose name could contain every character of the query.

        One bitwise AND per row; a full scan of 100k integer columns is a few
        milliseconds, which is cheaper than maintaining a separate name index.
        """
        try:
            return self.conn.execute(
                "SELECT id, path, name, kind, size, mtime FROM files "
                "WHERE (char_mask & ?) = ? ORDER BY mtime DESC LIMIT ?",
                (mask, mask, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            return []

    def all_files(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT id, path, name, kind, size, mtime FROM files"
        ).fetchall()

    def resolve_paths(self, paths: Sequence[str]) -> dict[str, int]:
        """Map as-written paths to file ids, ignoring slash direction and case.

        Used by the kensaku import: their config stores absolute Windows paths
        with backslashes, and a path that differs only in case is the same file.
        One full scan of the files table is fine here — an import runs once, and
        100k short strings is a fraction of a second.
        """
        wanted = {path: normalize_path(path) for path in paths}
        if not wanted:
            return {}
        wanted_keys = set(wanted.values())
        index = {}
        # Preserve the last matching row for normalization collisions, but do
        # not allocate a normalized-path dictionary for every indexed file.
        for row in self.conn.execute("SELECT id, path FROM files"):
            key = normalize_path(row["path"])
            if key in wanted_keys:
                index[key] = int(row["id"])
        return {path: index[key] for path, key in wanted.items() if key in index}

    def file_rows_by_ids(self, ids: Iterable[int], *, include_name: bool = True,
                         include_doc_date: bool = False) -> list[sqlite3.Row]:
        ids = list(ids)
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))
        # Ranked search derives the basename from the canonical path and
        # never needs a second name string in its retained metadata rows.
        fields = "id, path, name, kind, size, mtime" if include_name else "id, path, kind, size, mtime"
        if include_doc_date:
            fields += ", doc_date"
        return self.conn.execute(
            f"SELECT {fields} FROM files WHERE id IN ({placeholders})",
            ids,
        ).fetchall()

    def _regex_documents(self) -> Iterator[tuple[int, str]]:
        """Stream documents in file order, reusing a bounded decoded prefix."""
        use_cache = self.readonly and self.cache is not None and not self.sealed
        version = self.conn.execute("PRAGMA data_version").fetchone()[0] if use_cache else None
        if self._regex_text_version != version:
            self._regex_texts.clear()
            self._regex_text_version = version
            self._regex_text_bytes = 0
            self._regex_text_complete = False

        args: tuple[int, ...] = ()
        lower_bound = ""
        if self._regex_texts:
            yield from self._regex_texts
            lower_bound = " AND f.id > ?"
            args = (self._regex_texts[-1][0],)
        if self._regex_text_complete:
            return

        # EXISTS preserves the scan budget for indexes containing text records
        # without searchable chunks. Resume after the last cached file.
        cursor = self.conn.execute(
            "SELECT f.id AS file_id, t.hash, t.raw_len, t.block_size, t.offsets, t.data "
            "FROM files f JOIN file_texts t ON t.hash = f.text_hash "
            "WHERE EXISTS (SELECT 1 FROM chunks c WHERE c.file_id = f.id)"
            + lower_bound + " ORDER BY f.id",
            args,
        )
        admit_blocks = os.environ.get("AUTOFIND_SCAN_LOCAL_BLOCK_CACHE", "0") != "1"
        scan_cache: OrderedDict[bytes, str] | None = None if admit_blocks else OrderedDict()
        for row in cursor:
            document = (row["file_id"], _row_text(row, admit_blocks=admit_blocks, scan_cache=scan_cache))
            if use_cache:
                cost = getsizeof(document) + getsizeof(document[0]) + getsizeof(document[1]) + 16
                if (len(self._regex_texts) < REGEX_TEXT_CACHE_FILES
                        and self._regex_text_bytes + cost <= REGEX_TEXT_CACHE_BYTES):
                    self._regex_texts.append(document)
                    self._regex_text_bytes += cost
                else:
                    # The cache must remain contiguous in file order.
                    use_cache = False
            yield document
        self._regex_text_complete = use_cache

    def regex_chunks(self, pattern: str, limit: int) -> list[dict]:
        """Bounded regex scan over the stored document text.

        There is no `chunks.text` to ask SQLite about any more, so the scan
        inflates each file's text once and maps every match position back to the
        chunk that contains it. That is one regex pass over the corpus rather
        than one per chunk, which is what keeps a `re:` query in the same
        ballpark as the old full-table scan. It only runs for an explicit `re:`
        query, and the limit bounds the damage.
        """
        if _regex_is_unsafe(pattern):
            return []
        try:
            rx = re.compile(pattern)
        except re.error:
            return []
        # A cached prefix and newly fetched spans must see one SQLite version
        # even if the watcher commits while a search is reading the corpus.
        snapshot = self.readonly and self.cache is not None and not self.conn.in_transaction
        if snapshot:
            self.conn.execute("BEGIN")
        try:
            return self._match_regex_chunks(rx, limit)
        finally:
            if snapshot:
                self.conn.rollback()

    def _match_regex_chunks(self, rx: re.Pattern[str], limit: int) -> list[dict]:
        out: list[dict] = []
        scanned = 0
        for file_id, text in self._regex_documents():
            if not text:
                continue
            scanned += len(text)
            if scanned > MAX_REGEX_SCAN_BYTES:
                break  # a pathological query must not inflate the whole corpus
            rows = None
            skip_until = -1
            ordered_starts = False
            for match in rx.finditer(text):
                position = match.start()
                if position < skip_until:
                    continue
                if rows is None:
                    rows = self.conn.execute(
                        "SELECT c.id, c.ord, c.start, c.len, f.id AS file_id, "
                        "f.path, f.kind, f.size, f.mtime "
                        "FROM chunks c JOIN files f ON f.id = c.file_id "
                        "WHERE c.file_id = ? ORDER BY c.ord",
                        (file_id,),
                    ).fetchall()
                    if not rows:
                        break
                    starts = [int(row["start"]) for row in rows]
                    seen: set[int] = set()
                    ordered_starts = len(starts) == 1 or all(
                        left <= right for left, right in pairwise(starts)
                    )
                index = bisect_right(starts, position) - 1
                if index < 0:
                    index = 0
                row = rows[index]
                start = int(row["start"])
                if position >= start + int(row["len"]):
                    continue  # the match fell in the gap between chunks
                chunk_id = int(row["id"])
                if chunk_id in seen:
                    continue
                seen.add(chunk_id)
                out.append({
                    "id": chunk_id,
                    "ord": int(row["ord"]),
                    "text": text[start:start + int(row["len"])],
                    "file_id": int(row["file_id"]),
                    "path": row["path"],
                    "kind": row["kind"],
                    "size": int(row["size"]),
                    "mtime": float(row["mtime"]),
                })
                if len(out) >= limit:
                    return out
                if ordered_starts:
                    # Later match starts are monotonic. Once this chunk is
                    # emitted every match before the next start maps to it,
                    # and the last chunk cannot nominate another result.
                    # Retain the regex iterator itself (including lookaround
                    # and zero-width semantics) and the legacy
                    # bisect path if old/corrupt spans are not sorted.
                    if index + 1 == len(rows):
                        break
                    skip_until = starts[index + 1]
        return out

    # ---------------------------------------------------------------- usage

    def record_open(self, file_id: int) -> None:
        self.conn.execute(
            "INSERT INTO usage(file_id, opens, last_open) VALUES(?, 1, ?) "
            "ON CONFLICT(file_id) DO UPDATE SET opens = opens + 1, last_open = excluded.last_open",
            (file_id, time.time()),
        )

    def usage_map(self) -> dict[int, tuple[int, float]]:
        try:
            rows = self.conn.execute("SELECT file_id, opens, last_open FROM usage").fetchall()
        except sqlite3.OperationalError:
            return {}
        return {int(row["file_id"]): (int(row["opens"]), float(row["last_open"])) for row in rows}

    def usage_for(self, ids: Iterable[int]) -> dict[int, tuple[int, float]]:
        """Read only the personal-use rows needed to score/render candidates.

        The primary-key lookup avoids decoding a long-lived profile's entire
        opens history for a small page. Bounded batches support exhaustive
        queries without exceeding SQLite's variable limit.
        """
        requested = dict.fromkeys(int(file_id) for file_id in ids)
        if not requested:
            return {}
        out: dict[int, tuple[int, float]] = {}
        try:
            if len(requested) >= 4096:
                # Broad/exhaustive searches often cover most of a profile's
                # usage history. One bounded table traversal avoids dozens
                # of IN statements, including the empty-history case.
                count = int(self.conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0])
                if count <= len(requested):
                    low, high = min(requested), max(requested)
                    if -(1 << 63) <= low <= high < (1 << 63):
                        if count == 0:
                            return {}
                        span = high - low + 1
                        # A compact exact mask is cheaper than keeping all
                        # candidate keys alive alongside the returned usage
                        # map when file ids are densely allocated.
                        selected = None
                        if span <= min(4 * len(requested), 4_000_000):
                            selected = bytearray(span)
                            for fid in requested:
                                selected[fid - low] = 1
                            requested.clear()
                        cursor = self.conn.cursor()
                        cursor.row_factory = None
                        for fid, opens, last_open in cursor.execute(
                            "SELECT file_id, opens, last_open FROM usage"
                        ):
                            if (fid in requested if selected is None else
                                    low <= fid <= high and selected[fid - low]):
                                out[int(fid)] = (int(opens), float(last_open))
                        return out
            wanted = list(requested)
            del requested
            for start in range(0, len(wanted), 900):
                batch = wanted[start:start + 900]
                marks = ",".join("?" * len(batch))
                rows = self.conn.execute(
                    "SELECT file_id, opens, last_open FROM usage WHERE file_id IN (" + marks + ")",
                    batch,
                )
                out.update((int(row["file_id"]), (int(row["opens"]), float(row["last_open"])))
                           for row in rows)
        except sqlite3.OperationalError:
            return {}
        return out

    # ------------------------------------------------------------- personal

    def pinned_ids(self, file_ids: Collection[int] | None = None) -> set[int]:
        return personal_store.pinned_ids(self.conn, file_ids)

    def pinned_rows(self, limit: int = 24) -> list[sqlite3.Row]:
        return personal_store.pinned_rows(self.conn, limit)

    def set_pin(self, file_id: int, pinned: bool) -> bool:
        return personal_store.set_pin(self.conn, file_id, pinned)

    def saved_searches(self, limit: int = 40) -> list[sqlite3.Row]:
        return personal_store.saved_searches(self.conn, limit)

    def save_search(self, query: str, label: str = "") -> int:
        return personal_store.save_search(self.conn, query, label)

    def drop_search(self, saved_id: int) -> bool:
        return personal_store.drop_search(self.conn, saved_id)

    def touch_search(self, query: str) -> None:
        personal_store.touch_search(self.conn, query)

    def aliases(self) -> dict[str, str]:
        return personal_store.aliases(self.conn)

    def set_alias(self, alias: str, expand: str) -> None:
        personal_store.set_alias(self.conn, alias, expand)

    def drop_alias(self, alias: str) -> bool:
        return personal_store.drop_alias(self.conn, alias)
    # ---------------------------------------------------------------- tags

    def set_note(self, file_id: int, text: str | None) -> bool:
        return personal_store.set_note(self.conn, file_id, text)

    def notes_for(self, file_ids: Iterable[int]) -> dict[int, str]:
        return personal_store.notes_for(self.conn, file_ids)

    def tag_colors(self) -> dict[str, str]:
        return personal_store.tag_colors(self.conn)

    def set_tag_color(self, tag: str, color: str | None) -> bool:
        return personal_store.set_tag_color(self.conn, tag, color)

    def tags_for(self, file_ids: Iterable[int]) -> dict[int, list[str]]:
        return personal_store.tags_for(self.conn, file_ids)

    def all_tags(self, limit: int = 200) -> list[dict]:
        return personal_store.all_tags(self.conn, limit)

    def set_tag(self, file_id: int, tag: str, on: bool = True) -> bool:
        return personal_store.set_tag(self.conn, file_id, tag, on)

    def set_tags(self, file_ids: Iterable[int], tag: str, on: bool = True) -> int:
        return personal_store.set_tags(self.conn, file_ids, tag, on)

    def _ranked_text_scope_ids(self, file_ids: Collection[int]) -> tuple[int, ...] | None:
        """Bounded canonical IDs, or None to retain full text scope."""
        if (self.sealed or len(file_ids) > 4096
                or any(type(fid) is not int or not -(1 << 63) <= fid < (1 << 63)
                       for fid in file_ids)):
            return None
        params = tuple(file_ids)
        try:
            variable_limit = self.conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
        except (AttributeError, sqlite3.Error):
            variable_limit = 999
        return params if len(params) <= variable_limit else None

    def ocr_scope(
        self, terms: Sequence[str], file_ids: Collection[int] | None = None,
    ) -> set[int]:
        """Files whose images' OCR text carries every term (AND).

        `ocr:invoice` is the answer to "the screenshot where the word invoice
        appears" — a question the name and the pixels' caption answer together.
        The same Unicode-lowered literal AND predicates apply to plain and
        sealed OCR text. Stream rows; a rare term should not retain all OCR
        documents in memory merely to test it.
        A small ranked candidate pool can use the existing file-id index.
        """
        clean = [str(term or "").strip().lower()[:120] for term in terms]
        clean = [term for term in clean if term]
        if not clean:
            return set()
        restriction = ""
        params: tuple[int, ...] = ()
        if file_ids is not None:
            scoped = self._ranked_text_scope_ids(file_ids)
            if scoped is None:
                return self.ocr_scope(terms) & set(file_ids)
            if not scoped:
                return set()
            params = scoped
            restriction = f" AND i.file_id IN ({','.join('?' * len(params))})"
        rows = self.conn.execute(
            "SELECT i.file_id, i.ocr_text FROM images i "
            "WHERE i.file_id IS NOT NULL AND i.ocr_text IS NOT NULL" + restriction,
            params,
        )
        scope: set[int] = set()
        try:
            for row in rows:
                text = (self._unseal_text(row[1]) or "").lower()
                if all(term in text for term in clean):
                    scope.add(int(row[0]))
        finally:
            # A locked vault or malformed row must release the read cursor.
            rows.close()
        return scope

    def email_scope(
        self, from_values: Sequence[str], subject_values: Sequence[str],
        file_ids: Collection[int] | None = None,
    ) -> set[int]:
        """Files whose mail headers match `from:` / `subject:` (each AND).

        Headers are part of the extracted text, so this decompresses only the
        email corpus — or its already-admitted ranked candidates — and
        matches the header line case-insensitively.
        """
        froms = [str(v or "").strip().lower()[:MAX_TEXT_FIELD_CHARS] for v in from_values]
        subjects = [str(v or "").strip().lower()[:MAX_TEXT_FIELD_CHARS] for v in subject_values]
        froms = [v for v in froms if v]
        subjects = [v for v in subjects if v]
        if not froms and not subjects:
            return set()
        restriction = ""
        params: tuple[int, ...] = ()
        if file_ids is not None:
            scoped = self._ranked_text_scope_ids(file_ids)
            if scoped is None:
                return self.email_scope(from_values, subject_values) & set(file_ids)
            if not scoped:
                return set()
            params = scoped
            restriction = f" AND id IN ({','.join('?' * len(params))})"
        rows = self.conn.execute(
            "SELECT id FROM files WHERE kind = 'email'" + restriction,
            params,
        ).fetchall()
        scope: set[int] = set()
        for row in rows:
            text = self.file_text(int(row[0])) or ""
            if (os.environ.get("AUTOFIND_BOUNDED_EMAIL_HEADERS", "0") == "1"
                    and len(text) >= 1024 * 1024 and text.count("\n") >= 1024):
                if _email_headers_match(text, froms, subjects):
                    scope.add(int(row[0]))
                # Release this full decoded archive before opening the next.
                del text
                continue
            text = text.lower()
            headers_from = []
            headers_subj = []
            for line in text.splitlines():
                if line.lower().startswith("from:"):
                    headers_from.append(line[5:].strip())
                elif line.lower().startswith("subject:"):
                    headers_subj.append(line[8:].strip())
            if all(any(v in header for header in headers_from) for v in froms)                     and all(any(v in header for header in headers_subj) for v in subjects):
                scope.add(int(row[0]))
        return scope

    def file_ids_for_tags(self, tags: Sequence[str], file_ids: Collection[int] | None = None) -> set[int]:
        """Files carrying every one of these tags (AND, not OR)."""
        clean = [" ".join(str(tag or "").split())[:64] for tag in tags]
        clean = [tag for tag in clean if tag]
        if not clean:
            return set()
        marks = ",".join("?" * len(clean))
        restriction = ""
        params: list[str | int] = [tag.lower() for tag in clean]
        if file_ids is not None:
            if not file_ids:
                return set()
            if len(file_ids) > 4096:
                return self.file_ids_for_tags(tags) & set(file_ids)
            restriction = f" AND file_id IN ({','.join('?' * len(file_ids))})"
            params.extend(file_ids)
        params.append(len({tag.lower() for tag in clean}))
        try:
            rows = self.conn.execute(
                "SELECT file_id FROM tags WHERE af_tag_lower(tag) IN "
                f"({marks}){restriction} GROUP BY file_id HAVING COUNT(DISTINCT af_tag_lower(tag)) = ?",
                params,
            ).fetchall()
        except sqlite3.OperationalError as exc:
            _reraises_unless_missing(exc)
            return set()
        return {int(row["file_id"]) for row in rows}

    # ---------------------------------------------------------- collections

    def collections(self) -> list[dict]:
        return personal_store.collections(self.conn)

    def collection_by_name(self, name: str) -> sqlite3.Row | None:
        return personal_store.collection_by_name(self.conn, name)

    def create_collection(self, name: str) -> int:
        return personal_store.create_collection(self.conn, name)

    def rename_collection(self, collection_id: int, name: str) -> bool:
        return personal_store.rename_collection(self.conn, collection_id, name)

    def drop_collection(self, collection_id: int) -> bool:
        return personal_store.drop_collection(self.conn, collection_id)

    def collection_ids(self, collection_id: int) -> set[int]:
        return personal_store.collection_ids(self.conn, collection_id)

    def collection_ids_for_names(self, names: Sequence[str], file_ids: Collection[int] | None = None) -> set[int]:
        return personal_store.collection_ids_for_names(self.conn, names, file_ids)

    def add_to_collection(self, collection_id: int, file_ids: Iterable[int]) -> int:
        return personal_store.add_to_collection(self.conn, collection_id, file_ids)

    def remove_from_collection(self, collection_id: int, file_ids: Iterable[int]) -> int:
        return personal_store.remove_from_collection(self.conn, collection_id, file_ids)
    # -------------------------------------------------------------- symbols

    def replace_symbols(self, file_id: int, symbols: Sequence[tuple[str, str, int, str]]) -> int:
        """Swap a file's definitions for a fresh set. Rows are (name, kind, line, text)."""
        self.conn.execute("DELETE FROM symbols WHERE file_id = ?", (file_id,))
        if not symbols:
            return 0
        sealed = self.sealed
        vault = vault_mod.current() if sealed else None
        if sealed and vault is None:
            raise vault_mod.VaultError(
                "the index is sealed but the vault key is not loaded"
            )
        self.conn.executemany(
            "INSERT INTO symbols(file_id, name, lowered, kind, line, text) VALUES(?, ?, ?, ?, ?, ?)",
            [
                (file_id, name, name.lower(), kind, line,
                 vault.seal(text.encode("utf-8")) if vault else text)
                for name, kind, line, text in symbols
            ],
        )
        return len(symbols)

    def find_symbols(self, name: str, limit: int = 40, offset: int = 0) -> list[dict]:
        """Exact name first, then prefix, then substring — one query, one order.

        A symbol search is almost always a name you half-remember, so the
        ordering has to put `parse_query` above `_parse_query_legacy` above
        everything that merely contains the letters. `offset` pages through
        that fixed order for MCP clients that show one page at a time.
        """
        needle = name.strip().lower()
        if not needle:
            return []
        offset = max(0, int(offset))
        try:
            rows = []
            if limit > 0:
                # The exact tier is first in the public order and has an
                # existing lowered-name index. A complete page made only
                # of exact matches proves that no prefix/substring row can
                # enter it, including at a nonzero offset.
                rows = self.conn.execute(
                    "SELECT s.id, s.name, s.kind, s.line, s.text, "
                    "       f.id AS file_id, f.path, f.name AS file_name, f.kind AS file_kind "
                    "FROM symbols s JOIN files f ON f.id = s.file_id "
                    "WHERE s.lowered = ? "
                    "ORDER BY length(s.name), f.path, s.line, s.id LIMIT ? OFFSET ?",
                    (needle, limit, offset),
                ).fetchall()
            if len(rows) != limit or limit <= 0:
                # A partially filled exact tier is not enough evidence:
                # keep the original global ranking, literal semantics and
                # pagination rather than silently dropping prefix matches.
                rows = self.conn.execute(
                    "SELECT s.id, s.name, s.kind, s.line, s.text, "
                    "       f.id AS file_id, f.path, f.name AS file_name, f.kind AS file_kind "
                    "FROM symbols s JOIN files f ON f.id = s.file_id "
                    "WHERE instr(s.lowered, ?) > 0 "
                    "ORDER BY CASE "
                    "  WHEN s.lowered = ? THEN 0 "
                    "  WHEN instr(s.lowered, ?) = 1 THEN 1 "
                    "  ELSE 2 END, length(s.name), f.path, s.line "
                    "LIMIT ? OFFSET ?",
                    (needle, needle, needle, limit, offset),
                ).fetchall()
        except sqlite3.OperationalError as exc:
            _reraises_unless_missing(exc)
            return []
        out = []
        for row in rows:
            entry = dict(row)
            entry["text"] = self._unseal_text(row["text"])
            out.append(entry)
        return out

    def symbol_count(self) -> int:
        try:
            return int(self.conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0])
        except sqlite3.OperationalError as exc:
            _reraises_unless_missing(exc)
            return 0

    def files_without_symbols(self, limit: int = 100_000) -> list[sqlite3.Row]:
        """Code files indexed before the symbols table existed."""
        try:
            return self.conn.execute(
                "SELECT id, path, kind FROM files "
                "WHERE kind = 'code' AND id NOT IN (SELECT file_id FROM symbols) "
                "LIMIT ?",
                (limit,),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            _reraises_unless_missing(exc)
            return []

    def stats(self) -> dict[str, object]:
        def scalar(sql: str) -> int:
            return int(self.conn.execute(sql).fetchone()[0])

        texts = scalar("SELECT COUNT(*) FROM file_texts")
        return {
            "files": scalar("SELECT COUNT(*) FROM files"),
            "chunks": scalar("SELECT COUNT(*) FROM chunks"),
            "vectors": scalar("SELECT COUNT(*) FROM file_vectors"),
            "images": scalar("SELECT COUNT(*) FROM images"),
            "ocr_images": scalar("SELECT COUNT(*) FROM images WHERE ocr_text IS NOT NULL AND ocr_text != ''"),
            # document texts stored once per content hash; a sealed row is one
            # whose blob carries the AFS1 prefix
            "texts": texts,
            # `data` is a BLOB; comparing it with the TEXT literal 'AFS1'
            # never matched, so the panel always showed 0 sealed texts.
            "texts_sealed": scalar(
                "SELECT COUNT(*) FROM file_texts "
                "WHERE hex(substr(CAST(data AS BLOB), 1, 4)) = '41465331'"
            ) if self.sealed else 0,
            "symbols": scalar("SELECT COUNT(*) FROM symbols"),
            "db_bytes": self.path.stat().st_size if self.path.exists() else 0,
            # the newest indexed file change: the minimal status bar renders
            # it as a live "updated N ago" timer
            "last_change": scalar("SELECT COALESCE(MAX(mtime), 0.0) FROM files"),
            "recent_searches": [
                {"q": r["q"], "at": r["at"]}
                for r in self.conn.execute(
                    "SELECT q, at FROM recent_searches ORDER BY at DESC LIMIT 10"
                ).fetchall()
            ] if self._table_exists("recent_searches") else [],
        }

    def _table_exists(self, name: str) -> bool:
        try:
            row = self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    def _invalidate_vectors(self) -> None:
        self._vec_gen += 1
        self._vec_key = None

    def generation_token(self, domain: str) -> tuple | None:
        """Opaque committed domain clock, or None for conservative fallback."""
        if not store_generation.enabled():
            return None
        identity = getattr(self, "_generation_identity", None)
        if identity is None:
            return None
        with self._generation_lock:
            return store_generation.read_token(self.conn, self.path, domain, identity)

    def index_stamp(self) -> tuple | None:
        """Verified duplicate-report generation; never just filesystem times.

        SQLite's data_version belongs to an individual connection. A unique
        per-reader nonce prevents unrelated connections with the same integer
        from validating each other's old reports. A verified optional clock
        can safely share a committed generation between pooled readers.
        """
        if not self.readonly or self.conn.in_transaction:
            return None
        try:
            file_id = packed_content.identity(self.path)
            if file_id is None or not file_id[-1] or file_id != self._packed_file_identity:
                return None
            before = self.conn.execute("PRAGMA data_version").fetchone()[0]
            clock = self.generation_token("result")
            after = self.conn.execute("PRAGMA data_version").fetchone()[0]
            if before != after or packed_content.identity(self.path) != file_id:
                return None
            if clock is not None:
                return ("clock", clock)
            return (file_id, self._read_cache_nonce, after)
        except (sqlite3.Error, OSError, TypeError, IndexError):
            return None

    def _stamps(self) -> tuple[int, int]:
        """(main file mtime_ns, -wal mtime_ns) — cheap proof nobody wrote."""
        stamps = []
        for candidate in (self.path, Path(str(self.path) + "-wal")):
            try:
                stamps.append(candidate.stat().st_mtime_ns)
            except OSError:
                stamps.append(0)
        return (stamps[0], stamps[1])

    def touch_check(self) -> None:
        """Drop the vector cache when another connection wrote to the file.

        A long-lived reader (the UI server) would otherwise keep serving the
        matrix it loaded at startup. WAL writes land in -wal first, so the main
        file's mtime alone is not enough.
        """
        key = self._stamps()
        if key != self._file_key:
            self._file_key = key
            self._invalidate_vectors()

    def close(self) -> None:
        with self._typo_lock:
            self._typo_corrections.clear()
            self._typo_stamp = None
        with packed_content.LOCK:
            packed_content.clear(self)
        # The pack, if one was checked out, goes back to the process-wide cache
        # (and closes only when this Store was its last user): unmapping it
        # here re-created it on the next request, ~55 ms on Windows per query.
        if self._checkout is not None:
            vecstore.PACKS.release(self.path, self._checkout)
            self._checkout = None
        vecstore.PACKS.unref(self.path)
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()


class VectorCache:
    """Compatibility facade over the shared packed-file vector cache.

    One immutable matrix is owned by store_file_vectors. Avoid a second
    timestamp-only cache tier, which could serve stale bits after a commit
    even when the underlying loader checks a SQLite generation.
    """

    def get(self, store: Store) -> tuple[np.ndarray, np.ndarray]:
        return store._load_vectors()

    def clear(self) -> None:
        file_vector_store.clear()


def reclassify_kinds(db_path: Path) -> int:
    """Re-apply the current extension/content rules to files already indexed.

    New extractors and new text extensions should help the existing library,
    not only files indexed tomorrow. Rows whose kind changes get their stored
    kind updated here; the next index run fills their text chunks.
    """
    from pathlib import Path

    from .scanner import KIND_BY_EXT, MEDIA_EXT

    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        # Classification and update must use the same write transaction. A
        # concurrent delete/insert can reuse an id after the SELECT; updating
        # that id from an obsolete pathname would misclassify another file.
        conn.execute("BEGIN IMMEDIATE")
        changed = 0
        last_id: int | None = None
        # A page is fully consumed before writing to its rows. The enclosing
        # writer reservation keeps the set of IDs stable across every page;
        # only kind changes, so keyset order cannot skip or duplicate rows.
        prefix = ("SELECT r.id,d.path || ? || r.name,r.kind FROM file_rows r "
                  "JOIN dirs d ON d.dir_id=r.dir_id ")
        while True:
            if last_id is None:
                rows = conn.execute(prefix + "ORDER BY r.id LIMIT ?", ("\\", 1024)).fetchall()
            else:
                rows = conn.execute(prefix + "WHERE r.id>? ORDER BY r.id LIMIT ?",
                                    ("\\", last_id, 1024)).fetchall()
            if not rows:
                break
            last_id = int(rows[-1][0])
            updates = []
            for file_id, path, kind in rows:
                # Only extension rules are deterministic from the stored row.
                # Indexing already sniffed unknown suffixes; do not reopen user
                # files during startup merely to reapply extension mappings.
                ext = Path(path).suffix.lower()
                fresh = KIND_BY_EXT.get(ext)
                if fresh is None and ext in MEDIA_EXT:
                    fresh = "other"
                if fresh is None or fresh == kind:
                    continue
                updates.append((fresh, file_id))
            if updates:
                conn.executemany("UPDATE file_rows SET kind = ? WHERE id = ?", updates)
                changed += len(updates)
        if changed:
            # Kind is part of the persisted name index and facets, even when
            # row counts, ids and file timestamps are unchanged.
            _set_meta(conn, "name_path_revision", str(int(_meta(conn, "name_path_revision") or 0) + 1))
        conn.commit()
        return changed
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
