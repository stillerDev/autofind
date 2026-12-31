"""Lifecycle helpers for the process-wide BM25 index cache."""

from __future__ import annotations

from typing import Any, cast


def clear_cache(cache: dict[str, Any], lock, mapped_index_type: type) -> None:
    """Clear the shared ranker state and release any mapped sidecar reader."""
    with lock:
        old = cache.get("index")
        cache["key"] = None
        cache["index"] = None
        cache["building_fp"] = None
        cache["fp"] = None
        cache["stale_fp"] = None
        cache["source_path"] = None
        # Any detached builder still computing postings now has an obsolete
        # generation and must not publish files or in-memory results.
        cache["generation"] = int(cache.get("generation", 0)) + 1
    if isinstance(old, mapped_index_type):
        cast(Any, old).close()
