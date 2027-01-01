"""Opt-in small-pool snippet deferral preserves pages while decoding fewer chunks."""

from unittest.mock import patch

from core import search
from core.embed import HashingEmbedder
from core.store import Store


def _build_store(tmp_path):
    embedder = HashingEmbedder()
    store = Store(tmp_path / "index.db", embedder.name, embedder.dim, ram_bm25=False)
    for i in range(40):
        path = str(tmp_path / f"report-{i}.txt")
        fid = store.upsert_file(path, 200 + i, 1000 + i, f"hash-{i}", "text")
        store.replace_chunks(
            fid,
            f"invoice project doc {i} quarterly budget review section {i % 5}",
        )
    store.commit()
    return store, embedder


def test_deferred_small_pool_matches_eager_and_decodes_only_visible(tmp_path, monkeypatch):
    store, embedder = _build_store(tmp_path)
    try:
        kwargs = {"limit": 5, "fuzzy_fast": False}
        queries = (
            "invoice", "invoice project", "quarterly budget", "report",
            '"invoice project"', "content:invoice", "ext:txt invoice",
        )
        for query in queries:
            for offset in (0, 7):
                monkeypatch.setenv("AUTOFIND_DEFER_SMALL_SNIPPETS", "0")
                eager = search.search_page(store, embedder, query, offset=offset, **kwargs)
                monkeypatch.setenv("AUTOFIND_DEFER_SMALL_SNIPPETS", "1")
                deferred = search.search_page(store, embedder, query, offset=offset, **kwargs)
                assert deferred == eager
                if query in ("invoice", "invoice project", "quarterly budget"):
                    assert all(hit.snippet for hit in deferred.hits)

        real_chunk_rows = store.chunk_rows
        text_requests = []

        def tracked(ids, **kw):
            if kw.get("include_text", True):
                text_requests.append(set(ids))
            return real_chunk_rows(ids, **kw)

        monkeypatch.setenv("AUTOFIND_DEFER_SMALL_SNIPPETS", "1")
        with patch.object(store, "chunk_rows", side_effect=tracked):
            page = search.search_page(store, embedder, "invoice", offset=0, **kwargs)
        assert len(page.hits) == 5
        assert all(hit.snippet for hit in page.hits)
        decoded = set().union(*text_requests)
        # Only the visible page needs chunk text; the discarded ranked tail
        # and the fixed grouping window are never decoded for snippets.
        visible_chunks = set()
        for hit in page.hits:
            row = store.conn.execute(
                "SELECT c.id FROM chunks c WHERE c.file_id = ? ORDER BY c.ord LIMIT 1",
                (hit.file_id,),
            ).fetchone()
            visible_chunks.add(int(row[0]))
        assert decoded == visible_chunks

        # Direct hybrid_search still receives no deferred set and keeps eager
        # snippets for every returned hit under the same opt-in environment.
        hits = search.hybrid_search(store, embedder, "invoice", limit=20, fuzzy_fast=False)
        assert len(hits) == 20
        assert all(hit.snippet for hit in hits)
    finally:
        store.close()
