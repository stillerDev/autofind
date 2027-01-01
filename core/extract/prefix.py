"""Bounded prefix reader with an allocation hint from the open file."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def read_prefix(path: str | Path, max_bytes: int) -> bytes:
    """Avoid allocating the entire 20 MiB cap for short files."""
    with open(path, "rb") as handle:
        # Keep unusual/custom read-size semantics (including negative caps).
        if type(max_bytes) is not int or not 64 * 1024 < max_bytes <= sys.maxsize:
            return handle.read(max_bytes)
        # The opened file's size is an allocation hint, not an EOF proof.
        # Probe one byte beyond it and continue to the cap if the file grew.
        try:
            hint = os.fstat(handle.fileno()).st_size + 1
        except OSError:
            hint = 64 * 1024
        first = min(max_bytes, max(64 * 1024, hint))
        data = handle.read(first)
        if len(data) == first and first < max_bytes:
            data += handle.read(max_bytes - first)
        return data
