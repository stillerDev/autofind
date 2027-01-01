"""Optional checksummed Windows x64 packed file-vector lookup kernel."""
from __future__ import annotations

import ctypes as C
import hashlib
import sys
from functools import lru_cache
from pathlib import Path

from .lazynp import np

_ABI = 1
_DLL_DIR = Path(__file__).resolve().parent.parent / "native" / "filevec"
MIN_ROWS = 4096


@lru_cache(maxsize=1)
def _load_scores():
    if sys.platform != "win32":
        return None
    path = (_DLL_DIR / "af_filevec.dll").resolve()
    try:
        expected = (_DLL_DIR / "af_filevec.sha256").read_text(encoding="ascii").strip().lower()
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            return None
        library = C.CDLL(str(path), winmode=0x1000 | 0x100)
        library.af_filevec_abi.argtypes = []
        library.af_filevec_abi.restype = C.c_uint32
        if library.af_filevec_abi() != _ABI:
            return None
        score = library.af_filevec_scores
        score.argtypes = [C.c_void_p, C.c_size_t, C.c_size_t, C.c_void_p, C.c_size_t,
                          C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t]
        score.restype = C.c_int32
        return score
    except (OSError, ValueError, AttributeError, UnicodeError):
        return None


def lut_scores_native(bits, tables, active):
    """Use the original query tables and exact ascending float32 addition order.

    Return None for the established NumPy fallback. Only immutable contiguous
    packed rows are borrowed; the small LUT and result are query-local.
    """
    if (bits.ndim != 2 or bits.dtype != np.dtype("uint8")
            or not bits.flags.c_contiguous or not bits.flags.aligned):
        return None
    rows, cols = bits.shape
    if rows < MIN_ROWS or not 0 < cols <= 4096:
        return None
    if (tables.shape != (cols, 256) or tables.dtype != np.dtype("float32")
            or active.ndim != 1 or active.dtype.kind not in "iu" or not len(active)
            or len(active) > cols or active[0] < 0 or active[-1] >= cols
            or np.any(active[1:] <= active[:-1])):
        return None
    score = _load_scores()
    if score is None:
        return None
    try:
        columns = np.ascontiguousarray(active, dtype=np.uint32)
        # Preserve the already-computed float32 table bytes. In particular,
        # building only active GEMM columns could change floating ties.
        values = np.ascontiguousarray(tables[active], dtype=np.float32)
        if not np.isfinite(values).all():
            return None
        result = np.empty(rows, dtype=np.float32)
        if not columns.flags.aligned or not values.flags.aligned or not result.flags.aligned:
            return None
        ok = score(bits.ctypes.data, rows, cols, values.ctypes.data, values.size,
                   columns.ctypes.data, len(columns), result.ctypes.data, len(result))
        return result if ok == 1 else None
    except (OSError, ValueError, TypeError, MemoryError):
        return None
