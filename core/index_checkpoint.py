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
MIN_AVAILABLE_RAM_BYTES = 1024 * MIB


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


def _available_memory_bytes() -> int | None:
    try:
        import psutil

        return int(psutil.virtual_memory().available)
    except Exception:
        return None


def _empty_temp_schema(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_temp_master LIMIT 1").fetchone() is None


def _temp_store_choice(store: Store) -> int | None:
    if (os.environ.get("AUTOFIND_INDEX_TEMP_MEMORY") != "1" or store.readonly
            or os.environ.get("AUTOFIND_FAST_INDEX") == "1"):
        return None
    try:
        conn = store.conn
        # Changing temp_store deletes existing TEMP objects. Only switch a
        # clean writer, and keep the existing WAL/NORMAL durability policy.
        if conn.in_transaction or not _empty_temp_schema(conn):
            return None
        if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
            return None
        if int(conn.execute("PRAGMA synchronous").fetchone()[0]) != 1:
            return None
        original = int(conn.execute("PRAGMA temp_store").fetchone()[0])
        if original not in (0, 1):
            return None
        available = _available_memory_bytes()
        if available is None or available < MIN_AVAILABLE_RAM_BYTES:
            return None
        return original
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return None


@contextmanager
def indexing_temp_store_policy(store: Store) -> Iterator[int | None]:
    """Opt-in in-memory transient SQLite work during an index run.

    This is not a durability mode: WAL, synchronous=NORMAL, existing commits
    and file savepoints remain unchanged. It can greatly reduce process write
    I/O but transient memory is workload-dependent, so leave it off for low
    RAM profiles (and fail closed if available RAM cannot be established).
    The free-memory check is a guardrail, not a hard allocation bound.
    Never drop caller-owned TEMP objects to change or restore this preference.
    """
    original = _temp_store_choice(store)
    if original is None:
        yield None
        return
    try:
        store.conn.execute("PRAGMA temp_store=MEMORY")
    except sqlite3.Error:
        yield None
        return
    try:
        yield 2
    finally:
        # run_index commits or rolls back before this scope exits. If a custom
        # callback has since introduced TEMP objects, leave the preference on
        # this connection rather than destroying those objects on restoration.
        with suppress(sqlite3.Error):
            conn = store.conn
            if not conn.in_transaction and _empty_temp_schema(conn):
                conn.execute(f"PRAGMA temp_store={original}")


MIN_TRIM_WAL_BYTES = 16 * MIB


def trim_large_index_wal(store: Store) -> int:
    """Opt-in release of a large transient WAL after a successful index run.

    Never wait for a reader or another writer. SQLite alone checkpoints and
    truncates the WAL; a pinned snapshot is left intact. This is a disk-space
    preference, not lower durability or a change to the logical index size.
    """
    if (os.environ.get("AUTOFIND_INDEX_TRIM_WAL") != "1" or store.readonly
            or os.environ.get("AUTOFIND_FAST_INDEX") == "1"):
        return 0
    try:
        conn = store.conn
        if conn.in_transaction or str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
            return 0
        if int(conn.execute("PRAGMA synchronous").fetchone()[0]) != 1:
            return 0
        wal = store.path.with_name(store.path.name + "-wal")
        before = wal.stat().st_size
        if before <= MIN_TRIM_WAL_BYTES:
            return 0
        timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        conn.execute("PRAGMA busy_timeout=0")
        try:
            result = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            with suppress(sqlite3.Error):
                conn.execute(f"PRAGMA busy_timeout={timeout}")
        if result is None or int(result[0]):
            return 0
        after = wal.stat().st_size if wal.exists() else 0
        return max(0, before - after)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return 0  # best effort, never fail a completed index for optional maintenance
