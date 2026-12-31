"""Connection ownership for schema upgrades discovered by a read-only Store."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path


def upgrade_readonly_database(
    path: Path,
    schema_sql: str,
    migrate_connection: Callable[[sqlite3.Connection], None],
) -> None:
    """Use a short writer for a legacy index, tolerating genuinely read-only files.

    Vector migration stays out of this path because it depends on the selected
    vector backend and should not run just because a reader opened the index.
    """
    conn = None
    try:
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(schema_sql)
        migrate_connection(conn)
        conn.commit()
    except sqlite3.Error:
        pass
    finally:
        if conn is not None:
            conn.close()
