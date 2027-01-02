"""Application scenarios for starting an index run."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

from .config import MAX_FILE_BYTES, IndexConfig, rules_for_roots
from .scanner import dedupe_roots


def _valid_roots(value: object) -> bool:
    # A JSON string is iterable (by character), and a mapping is iterable
    # (by key). Neither is a list of folders the caller actually selected.
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


def start_index(payload: dict, config: IndexConfig, db_path: Path, job) -> dict:
    raw = payload.get("roots", [])
    if not _valid_roots(raw):
        return {"started": False, "roots": [], "error": "roots must be a list of non-empty strings", "status": 400}
    prune = payload.get("prune", False)
    if type(prune) is not bool:
        return {"started": False, "roots": [], "error": "prune must be a boolean", "status": 400}
    roots = dedupe_roots(raw or [])
    if not roots:
        return {"started": False, "roots": [], "error": "roots required", "status": 400}

    rules = rules_for_roots(config.home, roots)
    roots = list(rules)
    if not roots:
        return {
            "started": False,
            "roots": [],
            "error": "all requested roots are disabled by indexing rules",
            "conflict": True,
            "status": 409,
        }

    # The scanner applies each root's own policy. A single-root job may also
    # carry its exclusions in the config, but unioning multiple roots leaks
    # one root's exclusions into unrelated roots.
    extra_dirs = set(next(iter(rules.values()))["excluded_dirs"]) if len(rules) == 1 else set()
    job_config = replace(
        config, excluded_dirs=config.excluded_dirs | frozenset(extra_dirs)
    ) if extra_dirs else config

    started = job.start(roots, job_config, db_path, prune)
    return {"started": started, "roots": roots}


def start_folder_reindex(payload: dict, config: IndexConfig, db_path: Path, job) -> dict:
    if job.running:
        return {"error": "indexing is running; try again when it finishes", "status": 409}

    prune = payload.get("prune", False)
    if type(prune) is not bool:
        return {"error": "prune must be a boolean", "status": 400}

    raw = payload.get("folders")
    if raw is None:
        single = payload.get("folder") or payload.get("path")
        raw = [single] if isinstance(single, str) else []
    if not isinstance(raw, list) or not raw or len(raw) > 50:
        return {"error": "folder or folders required (at most 50)", "status": 400}

    roots: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return {"error": "folders must be non-empty strings", "status": 400}
        folder = Path(item.strip()).expanduser()
        if not folder.is_dir():
            return {"error": f"not a folder: {item}", "status": 400}
        roots.append(str(folder))

    roots = dedupe_roots(roots)
    started = job.start(roots, config, db_path, prune)
    return {"started": started, "roots": roots, "status": 202 if started else 409}


def watch_status(watcher) -> dict:
    return watcher.state.as_dict() if watcher else {"running": False}


def configure_watcher(payload: dict, config: IndexConfig, db_path: Path, state, default_roots, log, on_batch=None):
    if not payload.get("enabled", True):
        with state.watch_lock:
            if state.watcher is not None:
                if not state.watcher.stop():
                    return None, "live watcher is still stopping; retry when it finishes"
                state.watcher = None
        return {"running": False, "roots": []}, None

    raw = payload.get("roots", [])
    if not _valid_roots(raw):
        return None, "roots must be a list of non-empty strings"
    roots = raw or []
    if not roots:
        roots = default_roots()
    if not roots:
        return None, "no folders to watch"
    wanted = dedupe_roots(roots)
    idle_only = bool(payload.get("idle_only"))
    allow_remote = bool(payload.get("allow_remote"))

    with state.watch_lock:
        watcher = state.watcher
        if watcher is not None and watcher.state.running and watcher.roots == wanted \
                and watcher.idle_only == idle_only and watcher.allow_remote == allow_remote:
            return watcher.state.as_dict(), None
        if watcher is not None and not watcher.stop():
            return None, "live watcher is still stopping; retry when it finishes"
        from .watch import Watcher

        watcher = Watcher(
            wanted, config, db_path,
            on_batch=on_batch,
            pause_when=lambda: state.job.running,
            idle_only=idle_only,
            allow_remote=allow_remote,
        )
        watcher.log = log
        watcher.start()
        state.watcher = watcher
        return watcher.state.as_dict(), None


def _reindex_parent(path: str, memo: dict[str, str]) -> str:
    """Reuse exact Path.parent results for ordinary absolute file names."""
    if os.name == "nt":
        # UNC/device roots can consume the apparent final component as their
        # anchor. Keep the general Path parser for those or relative paths.
        if not (len(path) >= 3 and path[0].isascii() and path[0].isalpha()
                and path[1] == ":" and path[2] in "\\/"):
            return str(Path(path).parent)
        separator = max(path.rfind("\\"), path.rfind("/"))
    elif path.startswith("/"):
        separator = path.rfind("/")
    else:
        return str(Path(path).parent)
    leaf = path[separator + 1:]
    if not leaf or leaf in (".", ".."):
        return str(Path(path).parent)
    prefix = path[:separator + 1]
    parent = memo.get(prefix)
    if parent is None:
        parent = str(Path(path).parent)
        if len(memo) < 4096:
            memo[prefix] = parent
    return parent


def reindex_index(open_store, config: IndexConfig, db_path: Path, job) -> dict:
    store = open_store()
    streamed = os.environ.get("AUTOFIND_STREAM_REINDEX_ROOTS", "0") == "1"
    try:
        cursor = store.conn.execute("SELECT DISTINCT path FROM files")
        try:
            if streamed:
                # The folder set is the output; do not retain every file row.
                # Preserve the same SELECT/insertion order and Path semantics.
                memo: dict[str, str] = {}
                parents = {_reindex_parent(row["path"], memo) for row in cursor}
            else:
                rows = cursor.fetchall()
        finally:
            cursor.close()
    finally:
        store.close()
    if not streamed:
        parents = {str(Path(row["path"]).parent) for row in rows}
    roots = dedupe_roots(parents)
    roots = sorted(roots, key=str.casefold)
    if not roots:
        return {"error": "index is empty", "status": 409}
    started = job.start(roots, config, db_path, False)
    return {"started": started, "roots": roots, "status": 202 if started else 409}


def reindex_one(payload: dict, open_store, config: IndexConfig) -> dict:
    raw_id = payload.get("id")
    try:
        file_id = int(raw_id) if raw_id is not None else 0
    except (TypeError, ValueError):
        return {"error": "id required", "status": 400}

    store = open_store()
    try:
        row = store.file_by_id(file_id)
        if row is None:
            return {"error": "no such file", "status": 404}
        path = Path(row["path"])
        if not path.exists():
            return {"error": "file is gone from disk", "status": 410}
        from .embed import get_embedder
        from .indexer import index_single

        embedder = get_embedder("auto", config.model_dir)
        try:
            count = index_single(store, embedder, path, config)
        except (OSError, ValueError) as exc:
            store.rollback()
            return {"error": str(exc), "status": 422}
        return {"id": file_id, "chunks": count, "ok": True}
    finally:
        store.close()


def index_screenshot(payload: dict, home: Path, config: IndexConfig, job_running, write) -> dict:
    from .embed import get_embedder
    from .indexer import index_single

    raw = payload.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return {"error": "path required", "status": 400}
    try:
        path = Path(raw).resolve()
        screenshots = (home / "screenshots").resolve()
        path.relative_to(screenshots)
        size = path.stat().st_size
    except (OSError, ValueError):
        return {"error": "path must be a file inside the screenshots folder", "status": 400}
    if size > MAX_FILE_BYTES:
        return {"error": "screenshot is too large", "status": 413}
    if job_running():
        return {"error": "indexing is already running", "status": 409}

    embedder = get_embedder("auto", config.model_dir)
    count = write(lambda store: index_single(store, embedder, path, config))
    return {"path": str(path), "chunks": count, "ok": True}
