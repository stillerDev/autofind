"""Optional checksummed Windows x64 packed-path listing top-k kernel."""
from __future__ import annotations

import ctypes as C
import hashlib
import sys
from functools import lru_cache
from pathlib import Path

from .lazynp import np

_DLL_DIR = Path(__file__).resolve().parent.parent / "native" / "listing"
MIN_ROWS = 4096


def _checked_library():
    if sys.platform != "win32":
        return None
    path = (_DLL_DIR / "af_listing.dll").resolve()
    try:
        expected = (_DLL_DIR / "af_listing.sha256").read_text(encoding="ascii").strip().lower()
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            return None
        library = C.CDLL(str(path), winmode=0x1000 | 0x100)
        library.af_listing_abi.argtypes = []
        library.af_listing_abi.restype = C.c_uint32
        if library.af_listing_abi() != 1:
            return None
        return library
    except (OSError, ValueError, AttributeError, UnicodeError):
        return None


@lru_cache(maxsize=1)
def _load_prefix():
    library = _checked_library()
    if library is None:
        return None
    try:
        prefix = library.af_listing_prefix
        prefix.argtypes = [C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t,
                           C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t, C.c_uint8]
        prefix.restype = C.c_int32
        return prefix
    except (OSError, ValueError, AttributeError, UnicodeError):
        return None


def path_prefix_native(index, positions, keep: int, *, strict_utf8: bool = False):
    """Borrow immutable columns; use Python fallback on anything unsupported."""
    if len(positions) < MIN_ROWS or not 0 < keep <= 131_072 or keep * 4 >= len(positions):
        return None
    paths, offsets = index.path_blob_array, index.path_offsets
    if (paths.ndim != 1 or paths.dtype != np.dtype("uint8") or not paths.flags.c_contiguous
            or offsets.ndim != 1 or offsets.dtype != np.dtype("int64")
            or not offsets.flags.c_contiguous or len(offsets) != len(index) + 1
            or positions.ndim != 1 or positions.dtype != np.dtype("int64")
            or not positions.flags.c_contiguous or not positions.flags.aligned):
        return None
    prefix = _load_prefix()
    if prefix is None:
        return None
    try:
        result = np.empty(keep, dtype=np.int64)
        if not result.flags.aligned:
            return None
        ok = prefix(paths.ctypes.data, paths.size, offsets.ctypes.data, offsets.size,
                    positions.ctypes.data, positions.size, result.ctypes.data, keep, strict_utf8)
        return result.tolist() if ok == 1 else None
    except (OSError, ValueError, TypeError, MemoryError):
        return None
