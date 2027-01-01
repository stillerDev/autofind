"""Personal recency/frequency scoring with bounded usage lookup."""
from dataclasses import asdict
from unittest.mock import patch

from core import search
from core.embed import HashingEmbedder
from core.store import Store


def test_usage_batch_exact_and_search_page_parity(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_QUERY_PLAN", "1")
    monkeypatch.setenv("AUTOFIND_CONTENT_RECALL", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        ids = []
        for i in range(1250):
            fid = w.upsert_file(str(tmp_path / f"invoice-{i:04}.txt"),
                               50 + i % 4, 1700000000 + i % 6, f"h{i}", "text")
            ids.append(fid)
            text = "invoice project red apple" if i % 2 else "invoice budget green pear"
            w.replace_chunks(fid, text, vectors=e.encode_query(text).reshape(1, -1))
        w.conn.executemany("INSERT INTO usage(file_id,opens,last_open) VALUES(?,?,?)",
                           [(fid, fid % 77, 1800000000.0 - fid * 3600) for fid in ids[::2]])
        w.commit()
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
        all_usage = r.usage_map()
        wanted = [*ids[:1050], ids[0], 999999]
        assert r.usage_for(wanted) == {fid: all_usage[fid] for fid in wanted if fid in all_usage}
        assert r.usage_for([]) == {}
        with patch.object(search.time, "time", return_value=1800000000.0):
            queries = ("invoice", "invoice project", "invocie", "invoice size:>51b",
                       "content:invoice size:>51b", "notexistzzqq",
                       "type:text", "-name:invoice-000", "type:image")
            for q in queries:
                for sort in ("best", "largest", "oldest"):
                    for offset in (0, 7):
                        kwargs = {"limit": 12, "offset": offset, "sort": sort}
                        with patch.object(r, "usage_for", return_value=all_usage):
                            exp = search.search_page(r, e, q, usage=all_usage, **kwargs)
                        # Optimized ranked/listing paths never read all history.
                        # Unsupported sort:best listing uses the legacy full scan.
                        if sort == "best" and q.startswith(("type:", "-name:")):
                            actual = search.search_page(r, e, q, load_usage=True, **kwargs)
                        else:
                            with patch.object(r, "usage_map", side_effect=AssertionError("global usage scan")):
                                actual = search.search_page(r, e, q, load_usage=True, **kwargs)
                        assert asdict(exp) == asdict(actual), (q, sort, offset)

            # Explicit custom usage maps take precedence over the new loader,
            # even if empty; direct callers without usage keep prior semantics.
            with patch.object(r, "usage_for", side_effect=AssertionError("unexpected usage loader")):
                direct = search.search_page(r, e, "invoice", usage={})
                explicit = search.search_page(r, e, "invoice", usage={}, load_usage=True)
                implicit = search.search_page(r, e, "invoice")
                assert asdict(direct) == asdict(explicit) == asdict(implicit)


def test_broad_usage_exact_dense_sparse_empty_and_overflow(tmp_path):
    import pytest

    e = HashingEmbedder()
    with Store(tmp_path / "usage.db", e.name, e.dim, ram_bm25=False) as store:
        ids = [
            store.upsert_file(str(tmp_path / f"file-{i}.txt"), 10, i, str(i), "text")
            for i in range(5000)
        ]
        wanted = [*reversed(ids), ids[0], -100]
        assert store.usage_for(wanted) == {}
        store.conn.executemany(
            "INSERT INTO usage(file_id,opens,last_open) VALUES(?,?,?)",
            [(fid, i % 17, i * 1.5) for i, fid in enumerate(ids)],
        )
        store.commit()
        full = store.usage_map()
        for selected in (
            wanted, [*wanted, 999999999], ids[500:], ids[::2],
            [*ids[:4096], 1 << 62], ids[:50], [],
        ):
            assert store.usage_for(selected) == {
                fid: full[fid] for fid in selected if fid in full
            }
        # The broad path must not silently accept values that the SQLite
        # parameter-binding interface previously rejected.
        with pytest.raises(OverflowError):
            store.usage_for([*wanted, 1 << 70])
        store.conn.execute("DELETE FROM usage WHERE file_id > ?", (ids[10],))
        assert store.usage_for(wanted) == store.usage_map()
        store.conn.execute("DELETE FROM usage")
        assert store.usage_for(wanted) == {}
        with pytest.raises(OverflowError):
            store.usage_for([*wanted, 1 << 70])
