"""Optional exact per-posting BM25 scorer over existing numeric buffers."""

from __future__ import annotations

import ctypes as C
import hashlib
import sys
from functools import lru_cache
from pathlib import Path

from .lazynp import np

_DLL_DIR = Path(__file__).resolve().parent.parent / "native" / "bm25"
MIN_POSTINGS = 8192


@lru_cache(maxsize=1)
def _load_score():
    if sys.platform != "win32":
        return None
    path = (_DLL_DIR / "af_bm25.dll").resolve()
    try:
        expected = (_DLL_DIR / "af_bm25.sha256").read_text(encoding="ascii").strip().lower()
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            return None
        library = C.CDLL(str(path), winmode=0x1000 | 0x100)
        library.af_bm25_abi.argtypes = []
        library.af_bm25_abi.restype = C.c_uint32
        if library.af_bm25_abi() != 1:
            return None
        score = library.af_bm25_score
        score.argtypes = [
            C.c_void_p,
            C.c_void_p,
            C.c_size_t,
            C.c_void_p,
            C.c_void_p,
            C.c_size_t,
            C.c_double,
            C.c_double,
        ]
        score.restype = C.c_int32
        return score
    except (OSError, ValueError, AttributeError, UnicodeError):
        return None


def _call(score, positions, tfs, lengths, scores, avg, idf):
    return (
        score(
            positions.ctypes.data,
            tfs.ctypes.data,
            len(positions),
            lengths.ctypes.data,
            scores.ctypes.data,
            len(scores),
            avg,
            idf,
        )
        == 1
    )


@lru_cache(maxsize=1)
def _compatible_arithmetic() -> bool:
    """Reject other scalar-promotion rules or an incompatible native build.

    Keep Python's formula as the oracle. The small startup self-check covers
    widths, zero ties, and nonrepresentable f32 constants. Full regression
    tests compare many more postings and the untouched rank tail.
    """
    if np.__version__.partition(".")[0] != "2":
        return False
    score = _load_score()
    if score is None:
        return False
    try:
        # Keep the actual operation order and widths used in bm25._score_postings.
        lengths = np.tile(np.array([0.0, 1.0, 9.0, 53.0, 16777216.0], dtype=np.float32), 7)
        tfs = np.resize(np.array([0, 1, 2, 17, 127, 256, 65535], dtype=np.uint16), len(lengths))
        positions = np.arange(len(tfs), dtype=np.int32)
        denominator = tfs + 1.2 * (1.0 - 0.75 + 0.75 * lengths / 3.14159265358979)
        numerator = 1.193167 * (tfs * (1.2 + 1.0))
        if denominator.dtype != np.dtype("float32") or numerator.dtype != np.dtype("float64"):
            return False
        for avg, idf in ((3.14159265358979, 1.193167), (1e-4, 1e-7), (32767.2, 26.1)):
            scores = np.resize(np.array([-0.0, 0.0, 1.0, 0.03125], dtype=np.float32), len(lengths))
            expected = np.maximum(
                scores,
                (
                    idf * (tfs * (1.2 + 1.0)) / (tfs + 1.2 * (1.0 - 0.75 + 0.75 * lengths / avg))
                ).astype(np.float32),
            )
            if not _call(score, positions, tfs, lengths, scores, avg, idf) or not np.array_equal(
                expected.view(np.uint32), scores.view(np.uint32)
            ):
                return False
        return True
    except (OSError, ValueError, TypeError, MemoryError):
        return False


def score_postings(positions, tfs, lengths, scores, avg: float, idf: float) -> bool:
    """Update an unsealed RAM ranker's private token buffer; False is unchanged."""
    if len(positions) < MIN_POSTINGS:
        return False
    arrays = positions, tfs, lengths, scores
    expected = ("int32", "uint16", "float32", "float32")
    if any(
        a.ndim != 1 or a.dtype != np.dtype(dtype) or not a.flags.c_contiguous
        for a, dtype in zip(arrays, expected)
    ):
        return False
    if (
        len(tfs) != len(positions)
        or len(lengths) != len(scores)
        or not scores.flags.aligned
        or not scores.flags.writeable
        or any(np.may_share_memory(a, scores) for a in arrays[:-1])
    ):
        return False
    if not _compatible_arithmetic():
        return False
    score = _load_score()
    if score is None:
        return False
    try:
        return _call(score, positions, tfs, lengths, scores, avg, idf)
    except (OSError, ValueError, TypeError, MemoryError):
        return False
