"""Corpus questions that are not text queries: biggest, oldest, duplicated,
dead and most-used files.

kensaku's answer to all five is "grep the filesystem again". The index already
holds size, mtime, sha256 and the open counter — asking it is one SQL query
per question, and every answer respects privacy filters because the rows come
from the index, not from a fresh walk.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass


@dataclass(slots=True)
class Found:
    path: str
    name: str
    kind: str
    size: int
    mtime: float
    score: int | float = 0

    def as_row(self) -> tuple:
        return (self.name, self.path, self.kind, self.size, self.score)


def _rows(conn: sqlite3.Connection, sql: str, args: tuple = (), limit: int = 50) -> list[Found]:
    rows = conn.execute(sql + " LIMIT ?", (*args, limit)).fetchall()
    return [Found(path=r[0], name=r[1], kind=r[2], size=int(r[3] or 0),
                  mtime=float(r[4] or 0), score=r[5]) for r in rows]


def biggest(conn: sqlite3.Connection, min_mb: float = 0, limit: int = 50) -> list[Found]:
    floor = int(min_mb * 1048576)
    return _rows(
        conn,
        "SELECT path, name, kind, size, mtime, size AS score FROM files "
        "WHERE size >= ? ORDER BY size DESC",
        (floor,), limit,
    )


def stale(conn: sqlite3.Connection, days: float, limit: int = 50) -> list[Found]:
    import time as _time
    horizon = _time.time() - days * 86400
    return _rows(
        conn,
        "SELECT path, name, kind, size, mtime, CAST(mtime AS INT) AS score FROM files "
        "WHERE mtime <= ? ORDER BY mtime ASC",
        (horizon,), limit,
    )


def _sparse_duplicate_hashes(conn: sqlite3.Connection) -> bool:
    # The compact schema has a covering SHA index. Do not assume it when
    # callers use a legacy files table (or a database without that index).
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='view' AND name='files' AND EXISTS ("
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_files_sha256' "
        "AND tbl_name='file_rows')"
    ).fetchone() is None:
        return False
    # A heavily duplicated corpus would pay for both passes. Probe only the
    # two ends of the covering index; this guard affects work, never results.
    for order in ("ASC", "DESC"):
        total, distinct = conn.execute(
            "SELECT COUNT(*),COUNT(DISTINCT sha256) FROM ("
            "SELECT sha256 FROM file_rows WHERE length(sha256) > 0 "
            f"ORDER BY sha256 {order} LIMIT 256)"
        ).fetchone()
        if total < 256:
            return False
        if distinct * 4 > total * 3:
            return True
    return False


def duplicates(conn: sqlite3.Connection, limit: int = 50) -> list[Found]:
    """Same sha256 in two or more files: identical bytes, wherever they hide."""
    # A raw hash repeated fewer than twice cannot be duplicated in the
    # canonical view. The covering-index prefilter saves random row/dir
    # lookups for unique files. The canonical GROUP BY still proves counts,
    # so stale orphan file rows and legacy schemas retain their semantics.
    nominate = ""
    if _sparse_duplicate_hashes(conn):
        nominate = (
            "AND sha256 IN (SELECT sha256 FROM file_rows WHERE length(sha256) > 0 "
            "GROUP BY sha256 HAVING COUNT(*) > 1) "
        )
    return _rows(
        conn,
        "SELECT f.path, f.name, f.kind, f.size, f.mtime, d.copies AS score "
        "FROM files f JOIN ("
        # Empty TEXT/BLOB is the name-only sentinel, not a content hash.
        "  SELECT sha256, COUNT(*) AS copies FROM files WHERE length(sha256) > 0 "
        + nominate +
        "  GROUP BY sha256 HAVING COUNT(*) > 1"
        # The redundant outer predicate also permits the fresh partial index
        # for the join; every grouped hash is already nonempty.
        ") d ON d.sha256 = f.sha256 WHERE length(f.sha256) > 0 ORDER BY d.copies DESC, f.size DESC",
        (), limit,
    )


def _is_missing(path: str) -> bool:
    """Only a confirmed missing path is a candidate for index cleanup."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except (OSError, ValueError):
        return False  # unavailable, not proof of disappearance
    return False


def dead_paths(conn: sqlite3.Connection, limit: int = 100000) -> list[Found]:
    """Indexed paths that vanished from disk. Score is meaningless here; the
    caller decides whether to just list them or prune."""
    if limit == 0:
        return []
    rows = conn.execute(
        "SELECT path, name, kind, size, mtime, 0 FROM files"
    )
    found = []
    try:
        # Stop reading the SQLite cursor as soon as the requested page is
        # full; collecting every indexed path first wastes time and RAM.
        for r in rows:
            if _is_missing(r[0]):
                found.append(Found(path=r[0], name=r[1], kind=r[2], size=int(r[3] or 0),
                                   mtime=float(r[4] or 0)))
            if len(found) >= limit:
                break
    finally:
        rows.close()
    return found


def most_opened(conn: sqlite3.Connection, limit: int = 50) -> list[Found]:
    """The personal layer: what you actually open, not what merely matches."""
    return _rows(
        conn,
        "SELECT f.path, f.name, f.kind, f.size, f.mtime, u.opens AS score "
        "FROM files f JOIN usage u ON u.file_id = f.id "
        "WHERE u.opens > 0 ORDER BY u.opens DESC, u.last_open DESC",
        (), limit,
    )


def prune_dead(store, found: list[Found]) -> int:
    """Drop dead paths and everything attached to them from the index.

    The removal goes through `Store.drop_file` on purpose: it also unindexes
    the FTS postings, drops the file vector, releases the shared text row and
    clears the image row — a bare `DELETE FROM chunks/files` here used to leave
    every one of those behind, and the content channel kept answering with
    files that no longer existed.
    """
    removed = 0
    for item in found:
        # A file can reappear after the report was generated. Never discard
        # its indexed metadata on the strength of the stale observation.
        if not _is_missing(item.path):
            continue
        row = store.get_file(item.path)
        if row is None:
            continue
        store.drop_file(int(row["id"]))
        removed += 1
    store.commit()
    return removed
