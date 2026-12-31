"""Optional, checksummed native fuzzy scorer. The default engine is unchanged.

This borrows immutable NameIndex arrays for one synchronous call. The native
DLL is not needed for installation, and unsupported inputs use the existing
Python/NumPy implementation. Enable explicitly with AUTOFIND_NATIVE_FUZZY=1.
"""
from __future__ import annotations

import ctypes as C
import hashlib
import sys
from functools import lru_cache
from pathlib import Path

from .lazynp import np

_ABI = 1
_DLL_DIR = Path(__file__).resolve().parent.parent / "native" / "fuzzy"
MIN_CANDIDATES = 256


@lru_cache(maxsize=1)
def _load_rank():
    if sys.platform != "win32":
        return None
    path = (_DLL_DIR / "af_fuzzy.dll").resolve()
    try:
        expected = (_DLL_DIR / "af_fuzzy.sha256").read_text(encoding="ascii").strip().lower()
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            return None
        # Explicit DLL pathname and restricted dependency search; never load
        # a similarly named DLL from the working directory or PATH.
        library = C.CDLL(str(path), winmode=0x1000 | 0x100)
        library.af_fuzzy_abi.argtypes = []
        library.af_fuzzy_abi.restype = C.c_uint32
        if library.af_fuzzy_abi() != _ABI:
            return None
        rank = library.af_rank_subsequence
        rank.argtypes = [C.c_void_p, C.c_size_t, C.c_void_p, C.c_void_p, C.c_size_t,
                         C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t, C.c_bool,
                         C.c_void_p, C.c_void_p, C.c_size_t]
        rank.restype = C.c_ssize_t
        return rank
    except (OSError, ValueError, AttributeError, UnicodeError):
        return None


def rank_candidates(index, needle: str, candidates, limit: int):
    """Return ranked (file_id, score), or None to request the exact fallback."""
    rank = _load_rank()
    if rank is None:
        return None
    if limit <= 0 or not len(candidates):
        return []
    arrays = (index.blob_array, index.offsets, index.name_chars)
    expected = (np.dtype("uint8"), np.dtype("int64"), np.dtype("int32"))
    if any(a.dtype != dtype or a.ndim != 1 or not a.flags.c_contiguous or
           not a.flags.aligned for a, dtype in zip(arrays, expected)):
        return None
    if len(index.offsets) != len(index) + 1 or len(index.name_chars) != len(index):
        return None
    candidates = np.ascontiguousarray(candidates, dtype=np.int64)
    if candidates.ndim != 1 or not candidates.flags.aligned:
        return None
    encoded = needle.encode("utf-8", "surrogatepass")
    mode = needle.isascii() and all(0x20 <= ord(ch) < 0x7F for ch in needle)
    out_positions = np.empty(min(limit, len(candidates)), dtype=np.int64)
    out_scores = np.empty(len(out_positions), dtype=np.float64)
    count = rank(index.blob_array.ctypes.data, index.blob_array.nbytes,
                 index.offsets.ctypes.data, index.name_chars.ctypes.data, len(index),
                 candidates.ctypes.data, len(candidates), C.c_char_p(encoded), len(encoded), mode,
                 out_positions.ctypes.data, out_scores.ctypes.data, len(out_positions))
    if count < 0 or count > len(out_positions):
        return None
    return [(int(index.ids[p]), float(score)) for p, score in
            zip(out_positions[:count], out_scores[:count])]
