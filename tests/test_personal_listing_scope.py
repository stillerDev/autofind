from unittest.mock import patch

from core import nameindex, search
from core.embed import HashingEmbedder
from core.store import Store


def test_personal_metadata_listing_matches_legacy_and_updates(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        ids = []
        work = w.create_collection("Work")
        home = w.create_collection("Home")
        for i in range(650):
            kind = "image" if i % 23 == 0 else "email" if i % 31 == 0 else "text"
            ext = {"image": "png", "email": "eml", "text": "txt"}[kind]
            # Distinct directories avoid replacing same names; intentional
            # identical basenames and hashes exercise grouping.
            path = str(tmp_path / str(i) / ("A" if i % 2 else "B") / f"report-{i % 25}.{ext}")
            fid = w.upsert_file(path, 100 + i % 5, i % 7, f"hash{i % 25}", kind)
            ids.append(fid)
            if i % 2 == 0:
                w.set_tag(fid, "Invoice")
                w.add_to_collection(work, [fid])
            if i % 3 == 0:
                w.set_tag(fid, "Urgent")
                w.add_to_collection(home, [fid])
            if i % 5 == 0:
                w.record_open(fid)
                w.set_pin(fid, True)
            if kind == "image":
                w.upsert_image(path, fid, f"hash{i % 25}", 800, 600, 100, i % 7,
                               None, "invoice total" if i % 2 else "invoice paid",
                               "test", None, i)
            elif kind == "email":
                w.replace_chunks(fid, "From: Anna\nSubject: Budget\n\nmail body")
            elif i % 17 == 0:
                w.replace_chunks(fid, "secret text")
        w.commit()

        with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
            index = nameindex.load(r)
            page = search.search_page(r, e, "tag:Invoice", limit=10)
            assert page.facets and index._paths_view is None
            queries = (
                "tag:invoice", "tag:INVOICE tag:urgent", "collection:Work collection:Home",
                "collection:Home tag:invoice", "tag:missing", "collection:missing",
                "tag:invoice name:report -name:report-0", "tag:invoice size:>102b",
                "tag:invoice -content:secret", "tag:invoice modified:>1d",
                "ocr:invoice", "ocr:invoice ocr:paid tag:invoice",
                "from:anna subject:budget collection:Home", "subject:missing",
                "collection:Work type:image",
            )
            for query in queries:
                for sort in ("newest", "name", "oldest", "largest"):
                    for group, offset in ((True, 0), (False, 50), (True, 520)):
                        kwargs = {"limit": 7, "sort": sort, "group": group, "offset": offset}
                        with patch.object(search, "_simple_index_filters", return_value=False):
                            expected = search.search_page(r, e, query, **kwargs)
                        assert search.search_page(r, e, query, **kwargs) == expected

            # Membership writes must be reflected even without a name-index rebuild.
            before = search.search_page(r, e, "tag:invoice", limit=700, group=False)
            w.set_tag(ids[1], "invoice")
            w.set_tag(ids[0], "Invoice", False)
            w.commit()
            after = search.search_page(r, e, "tag:invoice", limit=700, group=False)
            assert before.total == after.total
            assert ids[1] in {h.file_id for h in after.hits}
            assert ids[0] not in {h.file_id for h in after.hits}
            w.add_to_collection(home, [ids[1]])
            w.commit()
            updated = search.search_page(r, e, "collection:Home tag:invoice", limit=700, group=False)
            assert ids[1] in {h.file_id for h in updated.hits}
    nameindex.NAME_CACHE.clear()

def test_ranked_personal_scope_matches_full_membership_and_live_updates(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "ranked.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        ids = []
        work = w.create_collection("Work")
        home = w.create_collection("Home")
        for i in range(300):
            fid = w.upsert_file(str(tmp_path / str(i) / f"invoice-{i}.txt"), 100+i,
                                i % 9, f"h{i}", "text")
            ids.append(fid)
            if i % 2 == 0:
                w.set_tag(fid, "Invoice")
                w.add_to_collection(work, [fid])
            if i % 3 == 0:
                w.set_tag(fid, "Urgent")
                w.add_to_collection(home, [fid])
            if i % 7 == 0:
                w.set_tag(fid, "\u043e\u0442\u0447\u0435\u0442")
            if i % 11 == 0:
                w.replace_chunks(fid, "invoice report")
        w.commit()
        with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
            for scope in (set(), set(ids[::5]), set(ids), set(range(1, 5000))):
                for tags in (["INVOICE"], ["Invoice", "urgent"], ["Invoice", "invoice"],
                             ["\u043e\u0442\u0447\u0435\u0442"], ["missing"], [""]):
                    assert r.file_ids_for_tags(tags, scope) == r.file_ids_for_tags(tags) & scope
                for names in (["WORK"], ["Work", "Home"], ["Home", "home"], ["missing"], [""]):
                    assert r.collection_ids_for_names(names, scope) == r.collection_ids_for_names(names) & scope
            original = search._tag_collection_scope

            def baseline(store, parsed, eligible=None):
                return original(store, parsed)

            queries = (
                "invoice tag:invoice", "invoice tag:invoice tag:urgent",
                "invoice collection:Work collection:Home", "invoice collection:Home tag:invoice",
                "invoice tag:missing", "invoice collection:missing",
                "invoice tag:invoice size:>120b", "invoice tag:invoice -name:invoice-1",
                "noresults tag:invoice", "invoice",
            )
            for query in queries:
                for sort in ("best", "name", "newest", "largest"):
                    kwargs = {"limit": 10, "sort": sort, "group": False}
                    with patch.object(search, "_tag_collection_scope", baseline):
                        expected = search.search_page(r, e, query, **kwargs)
                    assert search.search_page(r, e, query, **kwargs) == expected
            scope = {ids[0], ids[1]}
            assert r.file_ids_for_tags(["invoice"], scope) == {ids[0]}
            assert r.collection_ids_for_names(["work"], scope) == {ids[0]}
            w.set_tag(ids[0], "Invoice", False)
            w.set_tag(ids[1], "invoice")
            w.remove_from_collection(work, [ids[0]])
            w.add_to_collection(work, [ids[1]])
            w.commit()
            assert r.file_ids_for_tags(["invoice"], scope) == {ids[1]}
            assert r.collection_ids_for_names(["work"], scope) == {ids[1]}
    nameindex.NAME_CACHE.clear()
