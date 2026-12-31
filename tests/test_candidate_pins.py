"""Bounded pin lookup preserves ranking boosts, stars and live edits."""
from unittest.mock import patch

from core import search
from core.embed import HashingEmbedder
from core.store import Store


def test_candidate_pins_match_complete_membership_and_ranked_payloads(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        ids = []
        for i in range(650):
            path = str(tmp_path / str(i) / f"invoice-{i % 41}.txt")
            fid = w.upsert_file(path, 100+i % 11, i % 9, f"h{i % 51}", "text")
            ids.append(fid)
            if i % 5 == 0:
                w.replace_chunks(fid, "invoice report")
        w.commit()
        original = Store.pinned_ids

        def baseline(store, file_ids=None):
            return original(store)

        with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
            for pinned in ([], ids[::60], ids[:256], ids[:257], ids[::2]):
                w.conn.execute("DELETE FROM pins")
                w.conn.executemany("INSERT INTO pins(file_id,added_at) VALUES (?,1)",
                                   [(fid,) for fid in pinned])
                w.commit()
                for scope in (set(), set(ids[::7]), set(ids), set(range(1, 5000))):
                    assert r.pinned_ids(scope) == set(pinned) & scope
                for query in ("invoice", "name:invoice", "type:text", "invoice -name:invoice-1",
                              "invoice mode:exhaustive"):
                    for sort in ("best", "newest", "largest", "name"):
                        for group, offset in ((True, 0), (False, 50), (True, 520)):
                            kwargs = {"limit": 10, "sort": sort, "group": group, "offset": offset}
                            with patch.object(Store, "pinned_ids", baseline):
                                expected = search.search_page(r, e, query, **kwargs)
                            assert search.search_page(r, e, query, **kwargs) == expected
            scope = {ids[0], ids[1]}
            assert r.pinned_ids(scope) == {ids[0]}
            w.set_pin(ids[0], False)
            w.set_pin(ids[1], True)
            w.commit()
            assert r.pinned_ids(scope) == {ids[1]}
