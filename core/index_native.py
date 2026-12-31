"""Optional native text reader selection, cached within each process."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

_NATIVE: Any = None
_NATIVE_READ: Callable[..., tuple[str | None, bytes]] | None = None


def native_text() -> Any | None:
    """Return the optional afnative module, or None for the Python fallback.

    AUTOFIND_NO_NATIVE=1 disables the extension. AUTOFIND_NATIVE_CRT=1 selects
    the CRT reader instead of the Windows CreateFileW/ReadFile implementation.
    """
    global _NATIVE, _NATIVE_READ
    if _NATIVE is None:
        if os.environ.get("AUTOFIND_NO_NATIVE"):
            _NATIVE = False
            return None
        try:
            import afnative

            _NATIVE = afnative
        except Exception:
            _NATIVE = False
    if not _NATIVE:
        return None
    if _NATIVE_READ is None:
        win32 = getattr(_NATIVE, "read_text_digest_win32", None)
        _NATIVE_READ = (
            win32 if win32 is not None and not os.environ.get("AUTOFIND_NATIVE_CRT")
            else _NATIVE.read_text_digest
        )
    return _NATIVE


def native_reader() -> Callable[..., tuple[str | None, bytes]] | None:
    """Return the selected native reader, initializing selection if needed."""
    if native_text() is None:
        return None
    return _NATIVE_READ


def native_read_hints() -> bool:
    """The selected extension supports optional digest/omit-decode arguments."""
    return getattr(_NATIVE, "READ_HINTS", 0) == 1
