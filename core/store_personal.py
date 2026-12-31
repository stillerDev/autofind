"""SQLite operations for notes and tag color preferences."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Collection, Iterable, Sequence


def normalize_note(text: str | None) -> str:
    """The canonical persisted note representation."""
    return " ".join((text or "").split())[:2000]


def set_note(conn: sqlite3.Connection, file_id: int, text: str | None) -> bool:
    """Write or clear the human note on a file and preserve its commit point."""
    clean = normalize_note(text)
    if clean:
        conn.execute(
            "INSERT INTO notes(file_id, text, added_at) VALUES (?, ?, ?) "
            "ON CONFLICT(file_id) DO UPDATE SET text = excluded.text, "
            "added_at = excluded.added_at",
            (int(file_id), clean, time.time()),
        )
    else:
        conn.execute("DELETE FROM notes WHERE file_id = ?", (int(file_id),))
    conn.commit()
    return bool(clean)


def notes_for(conn: sqlite3.Connection, file_ids: Iterable[int]) -> dict[int, str]:
    ids = [int(file_id) for file_id in file_ids]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT file_id, text FROM notes WHERE file_id IN ({marks})", ids
    ).fetchall()
    return {int(row[0]): str(row[1]) for row in rows}


def tag_colors(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        str(row[0]): str(row[1])
        for row in conn.execute("SELECT tag, color FROM tag_colors")
    }


def set_tag_color(conn: sqlite3.Connection, tag: str, color: str | None) -> bool:
    """Set or remove a tag color, preserving the existing validation rules."""
    clean = " ".join(str(tag or "").split())[:64]
    if not clean:
        return False
    if color is None or color == "":
        conn.execute("DELETE FROM tag_colors WHERE tag = ?", (clean,))
        conn.commit()
        return True
    if not (len(color) == 7 and color.startswith("#")):
        return False
    conn.execute(
        "INSERT INTO tag_colors(tag, color) VALUES (?, ?) "
        "ON CONFLICT(tag) DO UPDATE SET color = excluded.color",
        (clean, color),
    )
    conn.commit()
    return True


def reraises_unless_missing(exc: sqlite3.OperationalError) -> None:
    """Tolerate an absent table on legacy indexes, but propagate other SQL errors."""
    if "no such table" not in str(exc).lower():
        raise exc


def tags_for(conn: sqlite3.Connection, file_ids: Iterable[int]) -> dict[int, list[str]]:
    ids = [int(file_id) for file_id in file_ids]
    if not ids:
        return {}
    out: dict[int, list[str]] = {}
    for start in range(0, len(ids), 400):
        block = ids[start:start + 400]
        try:
            rows = conn.execute(
                "SELECT file_id, MIN(tag) AS tag FROM tags WHERE file_id IN "
                f"({','.join('?' * len(block))}) GROUP BY file_id, af_tag_lower(tag) ORDER BY af_tag_lower(tag)",
                block,
            ).fetchall()
        except sqlite3.OperationalError as exc:
            reraises_unless_missing(exc)
            return {}
        for row in rows:
            out.setdefault(int(row["file_id"]), []).append(str(row["tag"]))
    return out


def all_tags(conn: sqlite3.Connection, limit: int = 200) -> list[dict]:
    try:
        rows = conn.execute(
            "SELECT MIN(tag) AS tag, COUNT(DISTINCT file_id) AS n FROM tags "
            "GROUP BY af_tag_lower(tag) ORDER BY n DESC, af_tag_lower(tag) LIMIT ?",
            (limit,),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        reraises_unless_missing(exc)
        return []
    return [{"tag": str(row["tag"]), "count": int(row["n"])} for row in rows]


def set_tag(conn: sqlite3.Connection, file_id: int, tag: str, on: bool = True) -> bool:
    clean = " ".join(str(tag or "").split())[:64]
    if not clean:
        return False
    if on:
        conn.execute(
            "INSERT INTO tags(file_id, tag, added_at) SELECT ?, ?, ? "
            "WHERE NOT EXISTS (SELECT 1 FROM tags WHERE file_id = ? AND af_tag_lower(tag) = af_tag_lower(?)) "
            "ON CONFLICT(file_id, tag) DO NOTHING",
            (int(file_id), clean, time.time(), int(file_id), clean),
        )
    else:
        conn.execute(
            "DELETE FROM tags WHERE file_id = ? AND af_tag_lower(tag) = af_tag_lower(?)",
            (int(file_id), clean),
        )
    return on


def set_tags(conn: sqlite3.Connection, file_ids: Iterable[int], tag: str, on: bool = True) -> int:
    changed = 0
    for file_id in {int(item) for item in file_ids}:
        set_tag(conn, file_id, tag, on)
        changed += 1
    return changed


def collections(conn: sqlite3.Connection) -> list[dict]:
    try:
        rows = conn.execute(
            "SELECT c.id, c.name, c.created, COUNT(cf.file_id) AS n "
            "FROM collections c LEFT JOIN collection_files cf "
            "ON cf.collection_id = c.id GROUP BY c.id "
            "ORDER BY af_tag_lower(c.name), c.id"
        ).fetchall()
    except sqlite3.OperationalError as exc:
        reraises_unless_missing(exc)
        return []
    return [
        {
            "id": int(row["id"]),
            "name": str(row["name"]),
            "created": float(row["created"] or 0.0),
            "count": int(row["n"] or 0),
        }
        for row in rows
    ]


def collection_by_name(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    clean = " ".join(str(name or "").split())[:96]
    if not clean:
        return None
    try:
        return conn.execute(
            "SELECT id, name, created FROM collections WHERE af_tag_lower(name) = ? "
            "ORDER BY (name = ?) DESC, id LIMIT 1",
            (clean.lower(), clean),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        reraises_unless_missing(exc)
        return None


def create_collection(conn: sqlite3.Connection, name: str) -> int:
    clean = " ".join(str(name or "").split())[:96]
    if not clean:
        return 0
    existing = collection_by_name(conn, clean)
    if existing is not None:
        return int(existing["id"])
    conn.execute(
        "INSERT INTO collections(name, created) SELECT ?, ? "
        "WHERE NOT EXISTS (SELECT 1 FROM collections WHERE af_tag_lower(name) = ?)",
        (clean, time.time(), clean.lower()),
    )
    row = collection_by_name(conn, clean)
    return int(row["id"]) if row else 0


def rename_collection(conn: sqlite3.Connection, collection_id: int, name: str) -> bool:
    clean = " ".join(str(name or "").split())[:96]
    if not clean:
        return False
    cursor = conn.execute(
        "UPDATE collections SET name = ? WHERE id = ?", (clean, int(collection_id))
    )
    return cursor.rowcount > 0


def drop_collection(conn: sqlite3.Connection, collection_id: int) -> bool:
    conn.execute(
        "DELETE FROM collection_files WHERE collection_id = ?", (int(collection_id),)
    )
    cursor = conn.execute(
        "DELETE FROM collections WHERE id = ?", (int(collection_id),)
    )
    return cursor.rowcount > 0


def collection_ids(conn: sqlite3.Connection, collection_id: int) -> set[int]:
    try:
        rows = conn.execute(
            "SELECT file_id FROM collection_files WHERE collection_id = ?",
            (int(collection_id),),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        reraises_unless_missing(exc)
        return set()
    return {int(row["file_id"]) for row in rows}


def collection_ids_for_names(conn: sqlite3.Connection, names: Sequence[str],
                             file_ids: Collection[int] | None = None) -> set[int]:
    clean = [" ".join(str(name or "").split())[:96] for name in names]
    clean = [name for name in clean if name]
    if not clean:
        return set()
    marks = ",".join("?" * len(clean))
    restriction = ""
    params: list[str | int] = [name.lower() for name in clean]
    if file_ids is not None:
        if not file_ids:
            return set()
        if len(file_ids) > 4096:
            return collection_ids_for_names(conn, names) & set(file_ids)
        restriction = f" AND cf.file_id IN ({','.join('?' * len(file_ids))})"
        params.extend(file_ids)
    try:
        rows = conn.execute(
            "SELECT DISTINCT cf.file_id FROM collection_files cf "
            "JOIN collections c ON c.id = cf.collection_id "
            f"WHERE af_tag_lower(c.name) IN ({marks}){restriction}",
            params,
        ).fetchall()
    except sqlite3.OperationalError as exc:
        reraises_unless_missing(exc)
        return set()
    return {int(row["file_id"]) for row in rows}


def add_to_collection(
    conn: sqlite3.Connection, collection_id: int, file_ids: Iterable[int]
) -> int:
    now = time.time()
    rows = [
        (int(collection_id), int(file_id), now)
        for file_id in {int(item) for item in file_ids}
    ]
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO collection_files(collection_id, file_id, added_at) "
        "VALUES(?, ?, ?) ON CONFLICT(collection_id, file_id) DO NOTHING",
        rows,
    )
    return len(rows)


def remove_from_collection(
    conn: sqlite3.Connection, collection_id: int, file_ids: Iterable[int]
) -> int:
    ids = [int(item) for item in {int(value) for value in file_ids}]
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    cursor = conn.execute(
        f"DELETE FROM collection_files WHERE collection_id = ? AND file_id IN ({marks})",
        [int(collection_id), *ids],
    )
    return max(0, cursor.rowcount)


def pinned_ids(conn: sqlite3.Connection, file_ids: Collection[int] | None = None) -> set[int]:
    if file_ids is not None and not file_ids:
        return set()
    try:
        if file_ids is None or len(file_ids) > 4096:
            rows = conn.execute("SELECT file_id FROM pins").fetchall()
            pinned = {int(row["file_id"]) for row in rows}
            return pinned if file_ids is None else pinned & set(file_ids)
        # Most profiles pin very few files. A bounded probe avoids preparing a
        # variable-sized IN clause for this overwhelmingly common small case.
        rows = conn.execute("SELECT file_id FROM pins LIMIT 257").fetchall()
        if len(rows) <= 256:
            return {int(row["file_id"]) for row in rows if int(row["file_id"]) in file_ids}
        marks = ",".join("?" * len(file_ids))
        rows = conn.execute(f"SELECT file_id FROM pins WHERE file_id IN ({marks})",
                            tuple(file_ids)).fetchall()
    except sqlite3.OperationalError as exc:
        reraises_unless_missing(exc)
        return set()
    return {int(row["file_id"]) for row in rows}


def pinned_rows(conn: sqlite3.Connection, limit: int = 24) -> list[sqlite3.Row]:
    try:
        return conn.execute(
            "SELECT f.id, f.path, f.name, f.kind, f.size, f.mtime, p.added_at "
            "FROM pins p JOIN files f ON f.id = p.file_id "
            "ORDER BY p.added_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        reraises_unless_missing(exc)
        return []


def set_pin(conn: sqlite3.Connection, file_id: int, pinned: bool) -> bool:
    if pinned:
        conn.execute(
            "INSERT INTO pins(file_id, added_at) VALUES(?, ?) "
            "ON CONFLICT(file_id) DO NOTHING",
            (file_id, time.time()),
        )
    else:
        conn.execute("DELETE FROM pins WHERE file_id = ?", (file_id,))
    return pinned


def saved_searches(conn: sqlite3.Connection, limit: int = 40) -> list[sqlite3.Row]:
    try:
        return conn.execute(
            "SELECT id, query, label, created, used, last_used FROM saved "
            "ORDER BY used DESC, last_used DESC, created DESC LIMIT ?",
            (limit,),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        reraises_unless_missing(exc)
        return []


def save_search(conn: sqlite3.Connection, query: str, label: str = "") -> int:
    now = time.time()
    conn.execute(
        "INSERT INTO saved(query, label, created) VALUES(?, ?, ?) "
        "ON CONFLICT(query) DO UPDATE SET label = excluded.label",
        (query, label, now),
    )
    row = conn.execute("SELECT id FROM saved WHERE query = ?", (query,)).fetchone()
    return int(row["id"]) if row else 0


def drop_search(conn: sqlite3.Connection, saved_id: int) -> bool:
    cursor = conn.execute("DELETE FROM saved WHERE id = ?", (saved_id,))
    return cursor.rowcount > 0


def touch_search(conn: sqlite3.Connection, query: str) -> None:
    conn.execute(
        "UPDATE saved SET used = used + 1, last_used = ? WHERE query = ?",
        (time.time(), query),
    )


def aliases(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        rows = conn.execute("SELECT alias, expand FROM aliases").fetchall()
    except sqlite3.OperationalError as exc:
        reraises_unless_missing(exc)
        return {}
    return {str(row["alias"]): str(row["expand"]) for row in rows}


def set_alias(conn: sqlite3.Connection, alias: str, expand: str) -> None:
    conn.execute(
        "INSERT INTO aliases(alias, expand) VALUES(?, ?) "
        "ON CONFLICT(alias) DO UPDATE SET expand = excluded.expand",
        (alias, expand),
    )


def drop_alias(conn: sqlite3.Connection, alias: str) -> bool:
    cursor = conn.execute("DELETE FROM aliases WHERE alias = ?", (alias,))
    return cursor.rowcount > 0


def save_search_query(conn: sqlite3.Connection, q: str) -> None:
    """Store up to ten recent queries; caller owns the transaction."""
    clean = q.strip()
    if not clean:
        return
    last = conn.execute(
        "SELECT q FROM recent_searches ORDER BY at DESC, rowid DESC LIMIT 1"
    ).fetchone()
    if last is not None and str(last[0]) == clean:
        return
    conn.execute(
        "INSERT INTO recent_searches(q, at) VALUES(?, ?)",
        (clean, time.time())
    )
    # `at` is unix seconds, so two searches in the same second tie. Keying
    # the trim on `at` deleted every row with that timestamp (or kept more
    # than ten); rowid is the unique tie-breaker.
    conn.execute(
        "DELETE FROM recent_searches WHERE rowid NOT IN "
        "(SELECT rowid FROM recent_searches ORDER BY at DESC, rowid DESC LIMIT 10)"
    )
