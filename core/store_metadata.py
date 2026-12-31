"""Small SQL operations for the Store metadata table."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator

FILE_PATH_PAGE_SIZE = 1024


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def get_meta_if_available(conn: sqlite3.Connection, key: str) -> str | None:
    """Tolerate a missing/locked metadata table where legacy callers did."""
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value "
        "WHERE meta.value IS NOT excluded.value",
        (key, value),
    )

def iter_file_path_rows(conn: sqlite3.Connection) -> Iterator[sqlite3.Row]:
    """Iterate bounded ID pages, safe to delete returned rows between pages.

    Consume a whole page before callers change the table; a live cursor
    modifying the rows it reads has undefined visibility in SQLite.
    A high-water ID bounds the pass even if another writer adds records.
    """
    upper = conn.execute("SELECT MAX(id) FROM files").fetchone()[0]
    if upper is None:
        return
    last_id: int | None = None
    while True:
        if last_id is None:
            rows = conn.execute(
                "SELECT id, path FROM files WHERE id <= ? ORDER BY id LIMIT ?",
                (upper, FILE_PATH_PAGE_SIZE),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, path FROM files WHERE id > ? AND id <= ? ORDER BY id LIMIT ?",
                (last_id, upper, FILE_PATH_PAGE_SIZE),
            ).fetchall()
        if not rows:
            return
        last_id = int(rows[-1]["id"])
        yield from rows
