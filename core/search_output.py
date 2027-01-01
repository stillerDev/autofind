"""Stable JSON projections for the HTTP search response."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta


def format_file_date(timestamp: float, *, date_only: bool = False) -> str:
    """Format local file time without losing a row to Windows CRT date limits."""
    pattern = "%Y-%m-%d" if date_only else "%Y-%m-%d %H:%M"
    try:
        return time.strftime(pattern, time.localtime(timestamp))
    except (OSError, OverflowError, ValueError):
        # Windows localtime rejects negative Unix seconds even though NTFS
        # can store them. Arithmetic avoids the CRT and labels the fallback.
        try:
            utc = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(seconds=timestamp)
        except (OverflowError, ValueError):
            return str(timestamp)
        return utc.strftime(pattern) + " UTC"


def comparison_payload(result: dict) -> dict:
    page = result["page"]
    return {
        "ms": round(result["elapsed"], 1),
        "total": page.total if page else 0,
        "approx": page.approx if page else False,
        "hits": [
            {"path": hit.path, "name": hit.name, "snippet": hit.snippet}
            for hit in (page.hits if page else [])
        ],
    }


def results_payload(result: dict, thumb_url) -> dict:
    page = result["page"]
    tags = result["tags"]
    return {
        "query": result["text"],
        "ms": round(result["elapsed"], 1),
        "total": page.total,
        "approx": page.approx,
        "offset": page.offset,
        "next_offset": page.next_offset,
        "sort": page.sort,
        "mode": page.mode,
        "chips": page.chips,
        "hints": page.hints,
        "suggestion": result.get("suggestion"),
        "translated": bool(result["translation"]["translated"]),
        "translation": result["translation"],
        "facets": page.facets,
        "groups": page.groups,
        "collapsed": page.collapsed,
        "hits": [
            {
                "file_id": hit.file_id,
                "path": hit.path,
                "name": hit.name,
                "kind": hit.kind,
                "score": hit.score,
                "snippet": hit.snippet,
                "channels": list(hit.channels),
                "mtime": hit.mtime,
                "size": hit.size,
                "is_image": hit.is_image,
                "width": hit.width,
                "height": hit.height,
                "group_size": hit.group_size,
                "group_reason": hit.group_reason,
                "group_members": list(hit.group_members),
                "pinned": hit.pinned,
                "symbol": hit.symbol,
                "opens": hit.opens,
                "last_open": hit.last_open,
                "tags": tags.get(hit.file_id, []),
                "thumb": thumb_url(hit.file_id) if hit.is_image else None,
            }
            for hit in page.hits
        ],
        "images": [
            {
                "file_id": image.file_id,
                "path": image.path,
                "name": image.name,
                "score": image.score,
                "thumb": thumb_url(image.file_id),
            }
            for image in result["images"]
        ],
    }


def similar_files(open_store, file_id: int, limit: int, thumb_url) -> dict:
    from .filevec import from_bits

    store = open_store()
    try:
        row = store.conn.execute(
            "SELECT bits FROM file_vectors WHERE file_id = ? AND dim = ?",
            (file_id, store.dim),
        ).fetchone()
        if row is None:
            return {"file_id": file_id, "files": [], "reason": "no file vector"}
        vector = from_bits(row["bits"], store.dim)
        neighbours = store.knn(vector, limit + 1)
        files = []
        for other_id, score in neighbours:
            other_id = int(other_id)
            if other_id == file_id:
                continue
            info = store.file_by_id(other_id)
            if info is None:
                continue
            files.append({
                "file_id": other_id,
                "path": info["path"],
                "name": info["name"],
                "kind": info["kind"],
                "score": round(float(score), 4),
                "thumb": thumb_url(other_id) if info["kind"] == "image" else None,
            })
            if len(files) >= limit:
                break
        return {"file_id": file_id, "files": files}
    finally:
        store.close()
