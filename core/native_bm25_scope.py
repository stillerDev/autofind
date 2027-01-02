"""Checked native row/CSR intersections for the optional scoped BM25 query plan."""

from __future__ import annotations

import ctypes as C
import hashlib
import sys
from functools import lru_cache
from pathlib import Path

from .lazynp import np

_DLL_DIR = Path(__file__).resolve().parent.parent / "native" / "bm25_scope"
MAX_SCOPE = 512
MAX_COMPOUNDS = 32


@lru_cache(maxsize=1)
def _load():
    if sys.platform != "win32":
        return None
    path = (_DLL_DIR / "af_bm25_scope.dll").resolve()
    try:
        expected = (_DLL_DIR / "af_bm25_scope.sha256").read_text(encoding="ascii").strip().lower()
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            return None
        library = C.CDLL(str(path), winmode=0x1000 | 0x100)
        library.af_bm25_scope_abi.argtypes = []
        library.af_bm25_scope_abi.restype = C.c_uint32
        if library.af_bm25_scope_abi() != 1:
            return None
        rows = library.af_bm25_scope_rows
        rows.argtypes = [
            C.c_void_p,
            C.c_size_t,
            C.c_void_p,
            C.c_size_t,
            C.c_void_p,
            C.c_size_t,
            C.c_void_p,
            C.c_size_t,
            C.c_double,
        ]
        rows.restype = C.c_ssize_t
        postings = library.af_bm25_scope_intersect
        postings.argtypes = [
            C.c_void_p,
            C.c_size_t,
            C.c_size_t,
            C.c_void_p,
            C.c_size_t,
            C.c_void_p,
            C.c_void_p,
        ]
        postings.restype = C.c_ssize_t
        common = library.af_bm25_scope_any_common
        common.argtypes = [C.c_void_p, C.c_void_p, C.c_size_t, C.c_size_t]
        common.restype = C.c_int32
        return rows, postings, common
    except (OSError, ValueError, AttributeError, UnicodeError):
        return None


def _column(a, dtype):
    return a.ndim == 1 and a.dtype == np.dtype(dtype) and a.flags.c_contiguous


class Scope:
    """One query's private <=512 row positions and reusable intersection outputs."""

    def __init__(self, rows, universe, postings, common):
        self.rows = rows
        self.universe = universe
        self._postings = postings
        self._common = common
        self._local = np.zeros(len(rows), dtype=np.int64)
        self._offset = np.zeros(len(rows), dtype=np.int64)

    def intersect(self, positions):
        if not _column(positions, "int32") or len(positions) > self.universe:
            return None
        n = self._postings(
            positions.ctypes.data,
            len(positions),
            self.universe,
            self.rows.ctypes.data,
            len(self.rows),
            self._local.ctypes.data,
            self._offset.ctypes.data,
        )
        if not 0 <= n <= len(self.rows):
            return None
        # These views expire at the next call; callers consume them immediately.
        return self._local[:n], self._offset[:n]

    def any_common(self, validated_positions):
        """Only for immutable compound postings previously intersected."""
        arrays = sorted(validated_positions, key=len)
        if not 1 <= len(arrays) <= MAX_COMPOUNDS or any(not _column(a, "int32") for a in arrays):
            return None
        ptrs = (C.c_void_p * len(arrays))(*(a.ctypes.data for a in arrays))
        lengths = (C.c_size_t * len(arrays))(*(len(a) for a in arrays))
        result = self._common(ptrs, lengths, len(arrays), self.universe)
        return bool(result) if result in (0, 1) else None


def select(index, allowed_chunks):
    """Map unchanged chunk IDs to their row positions; decline unsupported indexes."""
    ids, lengths = index.ids, index.doc_len
    count = len(ids)
    if (
        count < 16_384
        or not 1 <= len(allowed_chunks) <= MAX_SCOPE
        or len(allowed_chunks) * 100 >= count
        or ids.dtype not in (np.dtype("int32"), np.dtype("int64"))
        or ids.ndim != 1
        or not ids.flags.c_contiguous
        or not _column(lengths, "float32")
        or len(lengths) != count
    ):
        return None
    funcs = _load()
    if funcs is None:
        return None
    try:
        if any(not isinstance(i, (int, np.integer)) for i in allowed_chunks):
            return None
        wanted = np.array(sorted({int(i) for i in allowed_chunks}), dtype=np.int64)
        rows = np.zeros(MAX_SCOPE, dtype=np.int64)
        map_rows, postings, common = funcs
        n = map_rows(
            ids.ctypes.data,
            ids.itemsize,
            lengths.ctypes.data,
            count,
            wanted.ctypes.data,
            len(wanted),
            rows.ctypes.data,
            len(rows),
            index.avgdl,
        )
        if not 0 < n <= MAX_SCOPE or n * 100 >= count:
            return None
        return Scope(rows[:n], count, postings, common)
    except (OSError, ValueError, TypeError, OverflowError, MemoryError):
        return None
