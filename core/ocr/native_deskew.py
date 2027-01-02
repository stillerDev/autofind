"""Optional Windows x64 kernel for exact fused Indra thumbnail row scores."""
from __future__ import annotations

import ctypes as C
import hashlib
import math
import sys
from functools import lru_cache
from pathlib import Path

import numpy as np

_ABI = 1
_DLL_DIR = Path(__file__).resolve().parents[2] / "native" / "indra_deskew"
_MAX_SIDE = 800
_INVALID = 2**64 - 1


def _matches_runtime(score) -> bool:
    """One-time check of the installed NumPy scalar and rounding semantics."""
    from .indra import rotate

    # Odd/even dimensions give half-pixel ties at right angles. Mixed small
    # pixel values and a high-contrast field exercise border zero sampling,
    # rounded interpolation, and integer reduction with no model dependency.
    y, x = np.indices((12, 15))
    fields = ((x + y) % 4, (x * 53 + y * 137 + x * y * 19) % 256)
    for field in fields:
        ink = np.ascontiguousarray(field, dtype=np.uint8)
        h, w = ink.shape
        for degrees in (0., 90., -90., 45., -17.1, 0.1):
            turned = rotate(ink, degrees, False)
            rows = turned.astype(np.float64).sum(axis=1)
            diff = np.diff(rows)
            expected = float((diff * diff).sum())
            radians = math.radians(degrees)
            actual = score(ink.ctypes.data, ink.nbytes, w, h, math.sin(radians), math.cos(radians))
            if actual != expected:
                return False
    return True


@lru_cache(maxsize=1)
def _load():
    if (sys.platform != "win32" or C.sizeof(C.c_void_p) != 8
            or np.__version__.split(".", 1)[0] != "2"):
        return None
    path = (_DLL_DIR / "af_indra_deskew.dll").resolve()
    try:
        expected = (_DLL_DIR / "af_indra_deskew.sha256").read_text(encoding="ascii").strip().lower()
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            return None
        library = C.CDLL(str(path), winmode=0x1000 | 0x100)
        library.af_indra_deskew_abi.argtypes = []
        library.af_indra_deskew_abi.restype = C.c_uint32
        if library.af_indra_deskew_abi() != _ABI:
            return None
        score = library.af_indra_row_sharpness
        score.argtypes = [C.c_void_p, C.c_size_t, C.c_size_t, C.c_size_t, C.c_float, C.c_float]
        score.restype = C.c_uint64
        # Float scalar promotion differs across NumPy releases. Additionally
        # calibrate the actual installed runtime before trusting any score.
        return score if _matches_runtime(score) else None
    except (OSError, ValueError, AttributeError, UnicodeError, FloatingPointError):
        return None


def row_sharpness(ink, degrees: float) -> float | None:
    """Only contiguous u8 thumbnails; all other inputs use NumPy."""
    if (type(ink) is not np.ndarray or ink.ndim != 2 or ink.dtype != np.uint8
            or not ink.flags.c_contiguous or not math.isfinite(degrees)):
        return None
    h, w = ink.shape
    if not (0 < h <= _MAX_SIDE and 0 < w <= _MAX_SIDE):
        return None
    score = _load()
    if score is None:
        return None
    try:
        radians = math.radians(degrees)
        # Match NumPy scalar multiplication by a Python float against an f32
        # array: the scalar is rounded once, then every operation is f32.
        value = score(ink.ctypes.data, ink.nbytes, w, h, math.sin(radians), math.cos(radians))
        return float(value) if value != _INVALID else None
    except (OSError, ValueError, OverflowError, TypeError):
        return None
