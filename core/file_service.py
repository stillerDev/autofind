"""Indexed-file lookup and open policy for local file actions."""

from __future__ import annotations

from pathlib import Path

EXECUTABLE_SUFFIXES = {
    ".bat", ".cmd", ".exe", ".msi", ".scr", ".ps1", ".vbs",
    ".js", ".jar", ".lnk", ".url", ".reg", ".hta",
}


def resolve_open_target(open_store, file_id: int, reveal: bool) -> dict:
    if not file_id:
        return {"error": "id required", "status": 400}
    store = open_store()
    try:
        row = store.file_by_id(file_id)
    finally:
        store.close()
    if row is None:
        return {"error": "unknown file", "status": 404}
    path = str(row["path"])
    target = Path(path)
    if not target.exists():
        return {"error": "file is gone from disk", "status": 410}
    if not reveal and target.suffix.lower() in EXECUTABLE_SUFFIXES:
        return {
            "error": "refusing to launch an executable file; use 'show in folder'",
            "status": 400,
        }
    return {"path": path}
