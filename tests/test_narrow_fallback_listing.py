"""Small scoped canonical listings must not decode the entire name index."""
from unittest.mock import patch

import pytest

from core import nameindex, search
from core.embed import HashingEmbedder
from core.query import ParsedQuery
from core.store import Store


@pytest.mark.parametrize("bounded", ["0", "1"])
def test_narrow_fallback_listing_parity_and_cache_retention(tmp_path, monkeypatch, bounded):
    monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", bounded)
    db = tmp_path / "index.db"
    e = HashingEmbedder()
    root = str(tmp_path / "Scope-\u00df")
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        w.conn.executemany("INSERT INTO dirs(path) VALUES(?)", [(root,), (root + "Old",)])
        w.conn.executemany(
            "INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at) "
            "VALUES(?,?,?,?,?,x'',?,0)",
            ((i + 1, 1 if i < 80 else 2,
              f"{'Résumé' if i % 2 else '报告'}-{i:05d}.txt", 10 + i % 4, i % 7, "text")
             for i in range(9000)),
        )
        for fid in (1, 4, 6, 40, 81, 9000):
            w.set_tag(fid, "urgent")
            w.record_open(fid)
            w.set_pin(fid, True)
        w.replace_chunks(1, "private secret document")
        w.commit()
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
        index = nameindex.load(r)
        queries = [
            ParsedQuery(in_paths=[root], masks=["*.txt"] + [f"*missing{i}*" for i in range(32)]),
            ParsedQuery(tags=["urgent"], masks=["*.txt"] + [f"*missing{i}*" for i in range(32)]),
            ParsedQuery(in_paths=[str(tmp_path)], tags=["urgent"],
                        masks=["*.txt"] + [f"*missing{i}*" for i in range(32)]),
            ParsedQuery(in_paths=[root], tags=["urgent"], not_contents=["secret"],
                        masks=["*.txt"] + [f"*missing{i}*" for i in range(32)]),
        ]
        for query in queries:
            assert not search._simple_index_filters(query)
        params = [(q, sort, group) for q in queries for sort in search.SORTS for group in (False, True)]
        def page(q, sort, group):
            return search.search_page(r, e, "", parsed=q, sort=sort, limit=7, offset=1, group=group)
        actual = [page(*args) for args in params]
        plain_scope = ParsedQuery(in_paths=[root])
        direct = search.hybrid_search(r, e, plain_scope, sort="largest", offset=5, limit=7)
        assert direct
        assert index._paths_view is None
        assert index._names_view is None
        assert index._name_order is None
        assert index._newest_order is None
        assert actual[0].total == 80
        with patch.object(search, "_NARROW_FALLBACK_MIN_ROWS", 2**63):
            expected = [page(*args) for args in params]
            assert direct == search.hybrid_search(r, e, plain_scope, sort="largest", offset=5, limit=7)
        assert actual == expected
        # When global sort caches exist, retain their exact order and visibility.
        assert [page(*args) for args in params] == expected
    nameindex.NAME_CACHE.clear()
