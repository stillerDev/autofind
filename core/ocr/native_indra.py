"""Optional Rust reduction of Indra's existing labelled detector pixels."""

from __future__ import annotations

import ctypes as C
import hashlib
import sys
from functools import lru_cache
from pathlib import Path

import numpy as np

_DLL_DIR = Path(__file__).resolve().parents[2] / "native" / "indra"
MIN_PIXELS = 4096


@lru_cache(maxsize=1)
def _load_reduce():
    if sys.platform != "win32":
        return None
    path = (_DLL_DIR / "af_indra.dll").resolve()
    try:
        expected = (_DLL_DIR / "af_indra.sha256").read_text(encoding="ascii").strip().lower()
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            return None
        library = C.CDLL(str(path), winmode=0x1000 | 0x100)
        library.af_indra_abi.argtypes = []
        library.af_indra_abi.restype = C.c_uint32
        if library.af_indra_abi() != 1:
            return None
        reduce = library.af_indra_reduce_lines
        reduce.argtypes = [C.c_void_p] * 3 + [C.c_size_t] * 3 + [C.c_void_p] * 5
        reduce.restype = C.c_int32
        return reduce
    except (OSError, ValueError, AttributeError, UnicodeError):
        return None


def reduce_lines(out, labels, count: int, h: int, w: int):
    """Return original count/top/bottom/left/right columns, or None to fall back."""
    if (
        out.ndim != 3
        or out.shape[0] < 3
        or out.shape[1:] != (h, w)
        or labels.shape != (h, w)
        or out.dtype != np.dtype("float32")
        or labels.dtype != np.dtype("int32")
        or not out.flags.c_contiguous
        or not out.flags.aligned
        or not labels.flags.c_contiguous
        or not labels.flags.aligned
        or not 1 <= h <= 8_388_608
        or not 1 <= w <= 8_388_608
        or h * w < MIN_PIXELS
        or not 1 <= count <= h * w
    ):
        return None
    reducer = _load_reduce()
    if reducer is None:
        return None
    try:
        counts = np.zeros(count, dtype=np.int64)
        top_sum = np.zeros(count, dtype=np.float64)
        bot_sum = np.zeros(count, dtype=np.float64)
        left = np.zeros(count, dtype=np.int64)
        right = np.zeros(count, dtype=np.int64)
        ok = reducer(
            labels.ctypes.data,
            out[1].ctypes.data,
            out[2].ctypes.data,
            h,
            w,
            count,
            counts.ctypes.data,
            top_sum.ctypes.data,
            bot_sum.ctypes.data,
            left.ctypes.data,
            right.ctypes.data,
        )
        if ok != 1:
            return None
        return counts, top_sum, bot_sum, left, right
    except (OSError, ValueError, TypeError, MemoryError):
        return None
