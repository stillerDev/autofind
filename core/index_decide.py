"""Pure metadata decisions used before a file enters extraction."""

from __future__ import annotations

import os
import stat
from typing import Any

from .scanner import FileEntry


def metadata_is_unchanged(entry: FileEntry, existing: Any) -> bool:
    """Whether stored size and mtime allow skipping content work.

    Keep the historical sub-microsecond tolerance here; digest checks and
    duplicate detection remain later decisions in the indexing coordinator.
    """
    return (
        existing is not None
        and existing["size"] is not None
        and int(existing["size"]) == entry.size
        and abs(float(existing["mtime"]) - entry.mtime) < 1e-6
    )


def assert_snapshot_current(entry: FileEntry) -> None:
    """Reject stale extraction without replacing a valid previously indexed row.

    Size and mtime are the scanner's existing snapshot contract. This catches
    ordinary concurrent edits/deletions, not deliberately forged metadata.
    """
    current = os.stat(entry.path)
    if (not stat.S_ISREG(current.st_mode) or current.st_size != entry.size
            or current.st_mtime != entry.mtime):
        raise OSError("file changed during indexing; retry on the next run")
