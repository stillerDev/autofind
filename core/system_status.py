"""Reports for the local UI and health monitors."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from .__version__ import __version__
from .config import IndexConfig, portable_status
from .embed import get_embedder, get_visual_embedder
from .privacy import describe
from .store import Store


def status_report(
    config: IndexConfig,
    db_path: Path,
    default_roots: Callable[[], list[str]],
    watching: Callable[[], bool],
) -> dict:
    from .ocr import engine_report

    text_embedder = get_embedder("auto", config.model_dir)
    visual = get_visual_embedder(config.model_dir)
    return {
        "text_embedder": text_embedder.name,
        "visual_embedder": visual.name,
        "visual_supports_text": bool(getattr(visual, "supports_text", False)),
        "ocr": engine_report(config.ocr_languages),
        "privacy": {"enabled": config.privacy, "patterns": len(describe()["sensitive_dirs"])},
        "watching": watching(),
        "db": str(db_path),
        "default_roots": default_roots(),
        "portable": portable_status(config.home)["portable"],
        "version": __version__,
    }


def health_report(
    open_store: Callable[[], Store],
    started: float,
    working: Callable[[], bool],
) -> dict:
    """Report server liveness and index freshness."""
    store = open_store()
    try:
        # Both values describe one canonical index snapshot. SQLite can
        # compute them in a single scan, rather than revisiting the directory
        # join once for the count and again for the newest indexed timestamp.
        files, newest = store.conn.execute("SELECT COUNT(*), MAX(indexed_at) FROM files").fetchone()
        files = int(files)
    finally:
        store.close()
    return {
        "ok": True,
        "version": __version__,
        "uptime_s": round(time.time() - started, 1),
        "files": files,
        "last_index_age_s": round(time.time() - newest, 1) if newest else None,
        "working": working(),
    }


def index_self_test(open_store: Callable[[], Store]) -> dict:
    store = open_store()
    try:
        return store.self_test()
    finally:
        store.close()
