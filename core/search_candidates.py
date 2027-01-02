"""Candidate adapters for the independent search retrieval channels."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from typing import Any

from . import bm25, nameindex
from .store import Store


def bm25_candidates(
    store: Store,
    text: str,
    limit: int,
    strict_query: str | None,
    broad_query: Callable[[str], str | None],
    *, scope_ids: set[int] | None = None,
) -> list[tuple[int, float]]:
    """Retrieve BM25 candidates, preferring the warm index and widening thin FTS results."""
    if not text:
        return []

    if scope_ids is not None and not scope_ids:
        return []
    # Broad scopes keep the established backend and postfilter. Avoid a huge
    # SQL IN list, long scan and extra score/mask allocations on large queries.
    scoped = scope_ids is not None and len(scope_ids) <= 20_000
    index = store.inram_bm25()
    if index is not None:
        regular = type(index) is bm25.InRamBM25
        use_native = regular and os.environ.get("AUTOFIND_NATIVE_BM25_SCORE") == "1"
        use_scope = regular and scoped and os.environ.get("AUTOFIND_NATIVE_BM25_SCOPE") == "1"
        if (use_native or use_scope) and store.sealed:
            use_native = use_scope = False
        if scoped and scope_ids is not None:
            chunks = store.scoped_chunk_ids(scope_ids)
            if chunks is not None:
                if use_scope:
                    return index.search(text, limit, allowed_chunks=chunks,
                                        allow_native=use_native, allow_native_scope=True)
                if use_native:
                    return index.search(text, limit, allowed_chunks=chunks, allow_native=True)
                return index.search(text, limit, allowed_chunks=chunks)
        if use_native:
            return index.search(text, limit, allow_native=True)
        return index.search(text, limit)
    if not strict_query:
        return []

    def retrieve(query: str) -> list[tuple[int, float]]:
        if scope_ids is not None and scoped and len(scope_ids) <= 2_000:
            return store.bm25_scoped(query, limit, scope_ids)
        return store.bm25(query, limit)

    hits = retrieve(strict_query)
    if len(hits) < 3:
        # Strict AND is fast but requires every word; when it finds almost
        # nothing, re-run the OR form so partial matches still surface.
        wide = broad_query(text)
        if wide and wide != strict_query:
            broader = retrieve(wide)
            if len(broader) > len(hits):
                hits = broader
    return hits


def name_candidates(
    store: Store, text: str, limit: int, fast: bool | None = None
) -> list[tuple[int, float]]:
    """Retrieve fuzzy file-name matches through the suitable name-index backend."""
    use_numpy = ("numpy" in sys.modules) if fast is None else fast
    if use_numpy and not nameindex.sidecar_exists(store) and \
            nameindex.file_count(store) > nameindex.LARGE_CORPUS:
        # A 1M-file index needs ~15 s and ~1.5 GB to vectorise; the SQL scan
        # answers in ~170 ms instead, and the sidecar remains preferred.
        use_numpy = False
    if not use_numpy:
        return nameindex.search_rows(store, text, limit)
    index = nameindex.load(store)
    return index.search(text, limit)


def vector_candidates(
    store: Store, embedder: Any, text: str, limit: int
) -> list[tuple[int, float]]:
    """Encode a text query and retrieve its nearest indexed vectors."""
    return store.knn(embedder.encode_query(text), limit)


def visual_image_candidates(
    store: Store, visual: Any, query: str, limit: int
) -> list[tuple[int, float]]:
    """Retrieve image-vector candidates when the visual backend has a text encoder."""
    encoder = getattr(visual, "encode_text", None)
    if encoder is None:
        return []
    vector = encoder(query)
    if vector is None:
        return []
    return store.knn_images(vector, limit)
