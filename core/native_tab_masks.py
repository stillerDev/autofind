"""Optional Rust filter for common filename-tab masks; no extra persistent index."""

from __future__ import annotations

import ctypes as C
from functools import lru_cache

from .lazynp import np
from .native_listing import _checked_library


@lru_cache(maxsize=1)
def _load_filter():
    library = _checked_library()
    if library is None:
        return None
    try:
        func = library.af_listing_tab_masks
        func.argtypes = [C.c_void_p, C.c_size_t] * 4
        func.restype = C.c_int32
        return func
    except AttributeError:
        # Compatible older ABI-1 library without the optional export.
        return None


def filter_name_tab(index, matched, masks) -> bool:
    """Apply a supported exact OR to admitted rows. False leaves matched intact."""
    if len(index) < 4096 or not 1 <= len(masks) <= 16:
        return False
    if (
        matched.ndim != 1
        or matched.dtype != np.dtype("bool")
        or not matched.flags.writeable
        or len(matched) != len(index)
    ):
        return False
    raw = []
    for mask in dict.fromkeys(masks):
        if (
            not mask
            or len(mask) > 256
            or any(c in mask for c in "?[/\\\0")
            or (
                mask.count("*") > 1
                and not (mask.count("*") == 2 and mask.startswith("*") and mask.endswith("*"))
            )
        ):
            return False
        pattern = mask.encode("utf-8", "surrogatepass")
        if len(pattern) > 256:
            return False
        raw.append(pattern)
    encoded = b"\0".join(raw)
    if len(encoded) > 2048 or np.count_nonzero(matched) < 1024:
        return False
    data, offsets = index.path_lower_array, index.path_lower_offsets
    if (
        data.ndim != 1
        or data.dtype != np.dtype("uint8")
        or not data.flags.c_contiguous
        or offsets.ndim != 1
        or offsets.dtype != np.dtype("int64")
        or not offsets.flags.c_contiguous
        or len(offsets) != len(index) + 1
    ):
        return False
    fn = _load_filter()
    if fn is None:
        return False
    try:
        scratch = matched.copy(order="C")
        ok = fn(
            data.ctypes.data,
            data.size,
            offsets.ctypes.data,
            offsets.size,
            C.c_char_p(encoded),
            len(encoded),
            scratch.ctypes.data,
            scratch.size,
        )
        if ok != 1:
            return False
        matched[:] = scratch
        return True
    except (OSError, ValueError, TypeError, MemoryError):
        return False
