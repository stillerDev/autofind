"""Read-only user history and recent-file feeds."""

from __future__ import annotations


def search_history(open_store, limit: int) -> dict:
    import sqlite3

    store = open_store()
    try:
        rows = store.conn.execute(
            "SELECT q, MAX(at) AS at, MAX(rowid) AS rid, COUNT(*) AS repeats "
            "FROM recent_searches GROUP BY q "
            "ORDER BY at DESC, rid DESC LIMIT ?", (limit,)
        ).fetchall()
        saved = {
            str(row["query"]): row
            for row in store.conn.execute(
                "SELECT query, label, used, last_used FROM saved"
            ).fetchall()
        }
    except sqlite3.Error:
        rows, saved = [], {}
    finally:
        store.close()
    history = []
    for row in rows:
        text = str(row["q"])
        at = float(row["at"] or 0.0)
        entry = saved.get(text)
        uses = int(row["repeats"]) + (int(entry["used"]) if entry else 0)
        history.append({
            "query": text,
            "at": at,
            "uses": uses,
            "saved": bool(entry),
            "label": (entry["label"] or text) if entry else text,
            "last_used": float(entry["last_used"] or at) if entry else at,
        })
    return {"history": history}


def recent_files(open_store, limit: int, kind_key: str, ascending: bool,
                 kind_map: dict, looks_like_screenshot, thumb_url) -> dict:
    kinds = kind_map.get(kind_key)
    want_screenshots = not kinds and kind_key == "screenshot"
    store = open_store()
    try:
        where = ""
        params: list = []
        if kinds:
            marks = ",".join("?" for _ in kinds)
            where = f" WHERE f.kind IN ({marks})"
            params = list(kinds)
        elif want_screenshots:
            # Filter before LIMIT; otherwise a run of ordinary photos hides
            # every older screenshot despite their still being indexed.
            store.conn.create_function("af_is_screenshot", 1, lambda name: int(looks_like_screenshot(name or "")))
            where = " WHERE f.kind = 'image' AND af_is_screenshot(f.name)"
        import sqlite3

        direction = "ASC" if ascending else "DESC"
        try:
            # seen_at is computed from two tables, so the directory/name
            # index cannot satisfy its order. A sequential file-row scan
            # avoids random table lookups; sort only IDs and timestamps,
            # then project full paths/metadata for the selected rows.
            # Keep the canonical directory join before LIMIT, so malformed
            # orphan rows never displace valid files.
            rows = store.conn.execute(
                "SELECT f.id AS file_id, f.path, f.name, f.kind, f.size, f.mtime, chosen.seen_at "
                "FROM (SELECT f.id, COALESCE(NULLIF(u.last_open, 0), f.indexed_at, 0) AS seen_at "
                "FROM file_rows f NOT INDEXED CROSS JOIN dirs d ON d.dir_id = f.dir_id "
                "LEFT JOIN usage u ON u.file_id = f.id "
                f"{where} ORDER BY seen_at {direction}, f.id {direction} LIMIT ?) chosen "
                "JOIN files f ON f.id = chosen.id "
                f"ORDER BY chosen.seen_at {direction}, chosen.id {direction}",
                (*params, limit),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            # A genuinely read-only legacy index may still have the original
            # files table instead of the compact directory representation.
            if "no such " not in str(exc):
                raise
            rows = store.conn.execute(
                "SELECT f.id AS file_id, f.path, f.name, f.kind, f.size, f.mtime, "
                "COALESCE(NULLIF(u.last_open, 0), f.indexed_at, 0) AS seen_at "
                "FROM files f LEFT JOIN usage u ON u.file_id = f.id "
                f"{where} ORDER BY seen_at {direction}, f.id {direction} LIMIT ?",
                (*params, limit),
            ).fetchall()

    finally:
        store.close()
    recent = []
    for row in rows:
        name = row["name"] or ""
        suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        recent.append({
            "file_id": int(row["file_id"]),
            "path": row["path"],
            "name": name,
            "kind": row["kind"],
            "size": int(row["size"] or 0),
            "mtime": float(row["mtime"] or 0.0),
            "seen_at": float(row["seen_at"] or 0.0),
            "ext": suffix[:12],
            "thumb": thumb_url(row["file_id"]) if row["kind"] == "image" else None,
        })
        if len(recent) >= limit:
            break
    return {"recent": recent}


def tags(open_store) -> dict:
    store = open_store()
    try:
        return {"tags": store.all_tags()}
    finally:
        store.close()


def notes(open_store, ids: list[int] | None, limit: int, text_value) -> dict:
    store = open_store()
    try:
        if ids:
            return {"notes": store.notes_for(ids)}
        rows = store.conn.execute(
            # Scalar primary-key lookups preserve orphan-note metadata
            # without materializing the entire files view for a short page.
            "SELECT n.file_id, n.text, n.added_at, "
            "(SELECT f.path FROM files f WHERE f.id=n.file_id) AS path, "
            "(SELECT f.name FROM files f WHERE f.id=n.file_id) AS name "
            "FROM notes n "
            "ORDER BY n.added_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return {"notes": [
            {
                "file_id": int(row["file_id"]),
                "text": text_value(row["text"]),
                "added_at": float(row["added_at"] or 0.0),
                "path": row["path"] or "",
                "name": row["name"] or "",
            }
            for row in rows
        ]}
    finally:
        store.close()


def pinned_files(open_store, thumb_url) -> list[dict]:
    store = open_store()
    try:
        rows = store.pinned_rows()
        return [
            {
                "file_id": int(row["id"]),
                "path": row["path"],
                "name": row["name"],
                "kind": row["kind"],
                "size": int(row["size"] or 0),
                "mtime": float(row["mtime"] or 0.0),
                "added_at": float(row["added_at"] or 0.0),
                "is_image": row["kind"] == "image",
                "thumb": thumb_url(row["id"]) if row["kind"] == "image" else None,
            }
            for row in rows
        ]
    finally:
        store.close()


def saved_searches(open_store) -> list[dict]:
    store = open_store()
    try:
        rows = store.saved_searches()
        return [
            {
                "id": int(row["id"]),
                "query": row["query"],
                "label": row["label"] or row["query"],
                "created": float(row["created"] or 0.0),
                "used": int(row["used"] or 0),
                "last_used": float(row["last_used"] or 0.0),
            }
            for row in rows
        ]
    finally:
        store.close()


def aliases(open_store) -> list[dict]:
    store = open_store()
    try:
        table = store.aliases()
        return [
            {"alias": alias, "expand": expand}
            for alias, expand in sorted(table.items())
        ]
    finally:
        store.close()


def set_note(write, file_id: int, text: str | None) -> dict:
    """Persist one note through the caller-owned write transaction."""
    from .store_personal import normalize_note

    write(lambda store: store.set_note(file_id, text))
    return {"id": file_id, "ok": True, "text": normalize_note(text)}


def drop_note(write, file_id: int) -> dict:
    """Delete one note without invalidating the search result cache."""
    write(lambda store: store.set_note(file_id, None), invalidate=False)
    return {"id": file_id, "ok": True, "deleted": True}


def tag_colors(open_store) -> dict:
    store = open_store()
    try:
        return {"colors": store.tag_colors()}
    finally:
        store.close()


def set_tag_color(write, tag: str, color) -> dict:
    write(lambda store: store.set_tag_color(tag, color))
    return {"tag": tag, "color": color, "ok": True}


def set_tags(write, ids: list[int], tag: str, enabled: bool) -> dict:
    """Apply one normalized tag update using the caller's writer."""
    changed = write(lambda store: store.set_tags(ids, tag, enabled))
    return {"tag": tag, "on": enabled, "changed": changed, "ids": ids}


def create_collection(write, name: str) -> int:
    """Create a collection within the caller-owned write transaction."""
    return write(lambda store: store.create_collection(name))


def update_collection(write, action: str, collection_id: int,
                      ids: list[int] | None = None, name: str | None = None) -> None:
    """Apply a validated collection mutation through the caller's writer."""
    if action == "rename":
        write(lambda store: store.rename_collection(collection_id, name))
    elif action == "drop":
        write(lambda store: store.drop_collection(collection_id))
    elif action == "add":
        write(lambda store: store.add_to_collection(collection_id, ids or []))
    elif action == "remove":
        write(lambda store: store.remove_from_collection(collection_id, ids or []))
