"""Optional, checksummed native fuzzy scorer and dense literal nomination. The default engine is unchanged.

This borrows immutable NameIndex arrays for one synchronous call. The native
DLL is not needed for installation, and unsupported inputs use the existing
Python/NumPy implementation. Enable explicitly with AUTOFIND_NATIVE_FUZZY=1.
"""
from __future__ import annotations

import ctypes as C
import hashlib
import sys
from functools import lru_cache
from operator import index as integer_index
from pathlib import Path

from .lazynp import np

_ABI = 1
_DLL_DIR = Path(__file__).resolve().parent.parent / "native" / "fuzzy"
MIN_CANDIDATES = 256


def _checked_library():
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
        return library
    except (OSError, ValueError, AttributeError, UnicodeError):
        return None


@lru_cache(maxsize=1)
def _load_rank():
    library = _checked_library()
    if library is None:
        return None
    try:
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


@lru_cache(maxsize=1)
def _load_mask_rank():
    library = _checked_library()
    if library is None:
        return None
    try:
        rank = library.af_rank_masked_subsequence
        rank.argtypes = [C.c_void_p, C.c_size_t, C.c_void_p, C.c_void_p, C.c_void_p,
                         C.c_void_p, C.c_size_t, C.c_int64, C.c_void_p, C.c_size_t,
                         C.c_void_p, C.c_size_t, C.c_bool, C.c_void_p, C.c_void_p, C.c_size_t]
        rank.restype = C.c_ssize_t
        return rank
    except (OSError, ValueError, AttributeError, UnicodeError):
        # Older checksum-valid ABI-1 DLLs simply lack the optional export.
        return None


def rank_masked(index, needle: str, mask: int, skip: set[int] | None, limit: int):
    """Return (ranked hits, rare positions), or None for the legacy path.

    Fewer than MIN_CANDIDATES survivors still use NumPy scoring. Bounded
    position list eliminates full-corpus arrays even for a sparse mask.
    """
    if (not needle or not needle.isascii() or not all(0x20 <= ord(ch) < 0x7F for ch in needle)
            or not 1 <= limit <= 4096 or (skip is not None and len(skip) > 4096)
            or not 0 <= mask < 2**63 or len(index) < MIN_CANDIDATES):
        return None
    arrays = (index.blob_array, index.offsets, index.name_chars, index.name_len, index.masks)
    expected = (np.dtype("uint8"), np.dtype("int64"), np.dtype("int32"), np.dtype("int32"), np.dtype("int64"))
    # Unlike the old ABI-1 scorer, the new export handles actual mmap
    # layouts with deliberately unaligned numeric views via read_unaligned.
    if any(a.dtype != dtype or a.ndim != 1 or not a.flags.c_contiguous
           for a, dtype in zip(arrays, expected)):
        return None
    if (len(index.offsets) != len(index) + 1 or len(index.name_chars) != len(index)
            or len(index.masks) != len(index) or len(index.name_len) != len(index)
            or len(index.blob_array) >= (1 << 31)):
        return None
    rank = _load_mask_rank()
    if rank is None:
        return None
    try:
        omitted = np.asarray(sorted(integer_index(p) for p in skip or ()), dtype=np.int64)
        output_limit = min(limit, len(index))
        out_positions = np.empty(max(MIN_CANDIDATES, output_limit), dtype=np.int64)
        out_scores = np.empty(output_limit, dtype=np.float64)
        encoded = needle.encode("ascii")
        # On unaligned sidecars the previous path was NumPy, not Rust.
        # Its single-letter formula uses division rather than a reciprocal.
        numpy_single = not all(a.flags.aligned for a in arrays[:3])
        count = rank(index.blob_array.ctypes.data, index.blob_array.nbytes,
                     index.offsets.ctypes.data, index.name_chars.ctypes.data, index.name_len.ctypes.data,
                     index.masks.ctypes.data, len(index), mask, omitted.ctypes.data, len(omitted),
                     C.c_char_p(encoded), len(encoded), numpy_single, out_positions.ctypes.data,
                     out_scores.ctypes.data, output_limit)
        if -(MIN_CANDIDATES - 1) - 2 <= count <= -2:
            return None, out_positions[:-count - 2]
        if count < 0 or count > output_limit:
            return None
        return [(int(index.ids[p]), float(score)) for p, score in
                zip(out_positions[:count], out_scores[:count])], None
    except (OSError, ValueError, TypeError, OverflowError, MemoryError):
        return None


@lru_cache(maxsize=1)
def _load_literal():
    library = _checked_library()
    if library is None:
        return None
    try:
        literal = library.af_literal_positions
        literal.argtypes = [C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t,
                            C.c_void_p, C.c_size_t, C.c_void_p]
        literal.restype = C.c_ssize_t
        return literal
    except AttributeError:
        # Older ABI-1 DLLs did not provide the optional export.
        return None


def literal_positions(blob, offsets, encoded: bytes) -> set[int] | None:
    """Exact non-NUL token positions, or None for the established regex scan."""
    literal = _load_literal()
    if literal is None or not encoded or b"\x00" in encoded:
        return None
    if (
        blob.dtype != np.dtype("uint8") or offsets.dtype != np.dtype("int64")
        or blob.ndim != 1 or offsets.ndim != 1 or not len(offsets)
        or not blob.flags.c_contiguous or not offsets.flags.c_contiguous
        or not blob.flags.aligned or not offsets.flags.aligned
    ):
        return None
    rows = len(offsets) - 1
    if not rows:
        return set()
    try:
        output = np.empty(rows, dtype=np.int64)
    except MemoryError:
        return None
    count = literal(blob.ctypes.data, blob.nbytes, offsets.ctypes.data, rows,
                    C.c_char_p(encoded), len(encoded), output.ctypes.data)
    if count < 0 or count > rows:
        return None
    return set(output[:count].tolist())
