"""Optional connection-local checkpoint policy for actual index runs."""

from __future__ import annotations

import os
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .store import Store

MIB = 1024 * 1024
MAX_TARGET_BYTES = 16 * MIB
MIN_FREE_BYTES = 256 * MIB


def _target_pages(store: Store) -> tuple[int, int] | None:
    if (
        os.environ.get("AUTOFIND_WAL_CHECKPOINT_PAGES") != "4096"
        or os.environ.get("AUTOFIND_FAST_INDEX") == "1"
        or store.readonly
    ):
        return None
    try:
        # Never lower durability, touch non-WAL DBs, or override another
        # explicitly configured checkpoint policy.
        conn = store.conn
        if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
            return None
        if int(conn.execute("PRAGMA synchronous").fetchone()[0]) != 1:  # NORMAL
            return None
        original = int(conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0])
        if original != 1000:
            return None
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        if page_size <= 0:
            return None
        # 4096 standard 4KiB pages = 16MiB target. Larger SQLite pages are
        # scaled down; this remains a trigger, not a hard size cap.
        target = min(4096, MAX_TARGET_BYTES // page_size)
        if target <= original:
            return None
        free = shutil.disk_usage(store.path.resolve().parent).free
        if free < max(MIN_FREE_BYTES, 8 * target * page_size):
            return None
        return original, target
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return None


@contextmanager
def indexing_checkpoint_policy(store: Store) -> Iterator[int | None]:
    """Coalesce WAL checkpoints during one opted-in index run.

    The setting is per connection, never stored in the database. Existing
    commits remain durable/visible with the same synchronous mode. A pinned
    reader can still make WAL larger than the threshold. On any failure or
    low-space/unsupported configuration keep SQLite's existing policy.
    """
    choice = _target_pages(store)
    if choice is None:
        yield None
        return
    original, target = choice
    try:
        store.conn.execute(f"PRAGMA wal_autocheckpoint={target}")
    except sqlite3.Error:
        yield None
        return
    try:
        yield target
    finally:
        # A closed connection has already lost its local setting; do not mask
        # a primary extraction/cancellation failure while trying to reset it.
        with suppress(sqlite3.Error):
            store.conn.execute(f"PRAGMA wal_autocheckpoint={original}")
