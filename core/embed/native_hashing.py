"""Optional exact native accumulator for the hashing-384 model.

Python retains Unicode lower/regex semantics and NumPy retains log/L2 steps.
The checked DLL returns only the raw 384 float32 signed bucket counts.
"""
from __future__ import annotations

import ctypes as C
import hashlib
import sys
import zlib
from functools import lru_cache
from pathlib import Path

from ..lazynp import np

_DLL_DIR = Path(__file__).resolve().parents[2] / "native" / "hashing"
_ABI = 1
_DIM = 384
_MAX_TEXT = 1_000_000


def _call_native(accum, text: str, token_re, f32_add: bool):
    # Python's own \w Unicode semantics and lower() are authoritative: Rust
    # Unicode version differences cannot change token boundaries or case.
    tokens = "\0".join(token_re.findall(text.lower())).encode("utf-8")
    raw = np.empty(_DIM, dtype=np.float32)
    code = accum(C.c_char_p(tokens), len(tokens), f32_add, raw.ctypes.data, len(raw))
    return raw if code == 1 else None


@lru_cache(maxsize=1)
def _load():
    if sys.platform != "win32":
        return None
    path = (_DLL_DIR / "af_hashing.dll").resolve()
    try:
        expected = (_DLL_DIR / "af_hashing.sha256").read_text(encoding="ascii").strip().lower()
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            return None
        library = C.CDLL(str(path), winmode=0x1000 | 0x100)
        library.af_hashing_abi.argtypes = []
        library.af_hashing_abi.restype = C.c_uint32
        if library.af_hashing_abi() != _ABI:
            return None
        accum = library.af_hash_accumulate
        accum.argtypes = [C.c_void_p, C.c_size_t, C.c_bool, C.c_void_p, C.c_size_t]
        accum.restype = C.c_int32
        # NumPy's in-place scalar promotion changed in 2.x. Detect the actual
        # arithmetic, not the version, and validate bit parity before use.
        probe = np.array([-0.35], dtype=np.float32)
        probe[0] += 0.35
        f32_add = bool(probe[0] == 0.0)
        from .hashing import TOKEN_RE, _features

        texts = ("", "alpha alpha alphabet aaaa aaaaa aaaaaa 1234567",
                 "\u041f\u0420\u0418\u0412\u0415\u0422 \u043f\u0440\u0438\u0432\u0435\u0442 \u0442\u0435\u0441\u0442\u044b "
                 "\u0130stanbul \u62a5\u544a\u6587\u6863\u6d4b\u8bd5 \u00df\u00df\u00df\u00df\u00df foo_bar",
                 " ".join(f"sample_{i:04d}" for i in range(500)))
        for text in texts:
            baseline = np.zeros(_DIM, dtype=np.float32)
            for feature, weight in _features(text).items():
                digest = zlib.crc32(feature.encode("utf-8"))
                sign = 1.0 if (digest >> 20) & 1 else -1.0
                baseline[digest % _DIM] += sign * weight
            native = _call_native(accum, text, TOKEN_RE, f32_add)
            if native is None or baseline.tobytes() != native.tobytes():
                return None
        return accum, f32_add
    except (OSError, ValueError, AttributeError, UnicodeError, OverflowError):
        return None


def accelerate(text: str, token_re):
    if not isinstance(text, str) or len(text) > _MAX_TEXT:
        return None
    loaded = _load()
    if loaded is None:
        return None
    accum, f32_add = loaded
    try:
        return _call_native(accum, text, token_re, f32_add)
    except (UnicodeError, ValueError, OverflowError):
        return None
