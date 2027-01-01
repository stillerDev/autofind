"""Exhaustive ranked pages retain exact full totals, anchors and visible evidence."""
from unittest.mock import patch

from core import search
from core.embed import HashingEmbedder
from core.store import Store


def test_bounded_ranked_pages_match_unbounded_grouped_deep_and_personal_order(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_QUERY_PLAN", "0")
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim, ram_bm25=False) as store:
        ids = []
        for i in range(6000):
            # Large version groups can consume the whole fixed grouping head.
            directory = tmp_path / ("same" if i < 1000 else f"dir{i % 7}")
            name = f"report_v{i:04d}.txt"
            if i >= 5998:
                directory = tmp_path / "burst"
                name = f"report-screen-{i}.png"
            path = str(directory / name)
            kind = "image" if i >= 5998 else "text"
            fid = store.upsert_file(path, 50 + i % 17, 100000 + i, str(i), kind)
            ids.append(fid)
            if kind == "image":
                store.upsert_image(
                    path, fid, str(i), 1280, 960, 50 + i % 17, 100000 + i,
                    None, "invoice report screenshot", "test", None, 12345,
                )
                store.replace_chunks(fid, ["invoice report screenshot"])
        store.conn.executemany(
            "INSERT INTO usage(file_id,opens,last_open) VALUES(?,?,?)",
            [(fid, i % 11, 1800000000.0 - i * 1000) for i, fid in enumerate(ids[::3])],
        )
        for fid in ids[::313]:
            store.set_pin(fid, True)
        store.commit()
        real_rank = search._rank
        real_finalize = search.finalize_score
        def unbounded(*args, **kwargs):
            kwargs["listing_keep"] = None
            return real_rank(*args, **kwargs)

        with patch.object(search.time, "time", return_value=1800000000.0):
            for sort, group, offset in (
                ("best", True, 0), ("name", True, 0), ("newest", True, 0),
                ("oldest", True, 40), ("largest", True, 0),
                ("best", False, 120), ("name", False, 200),
                ("name", True, 5400), ("name", True, -1),
            ):
                kwargs = {
                    "sort": sort, "group": group, "offset": offset, "limit": 20,
                    "fuzzy_fast": False, "load_usage": True,
                }
                query = "report mode:exhaustive"
                with patch.object(search, "_rank", side_effect=unbounded):
                    expected = search.search_page(store, e, query, **kwargs)
                with patch.object(search, "finalize_score", wraps=real_finalize) as score:
                    actual = search.search_page(store, e, query, **kwargs)
                assert actual == expected
                if sort != "best" and 0 <= offset < 1000:
                    assert score.call_count <= (search.GROUP_WINDOW if group else 0) + offset + 20
                if sort == "best":
                    assert score.call_count == 6000
                if sort == "newest":
                    assert actual.hits[0].group_reason == "burst"
                    assert actual.hits[0].width == 1280
                    assert actual.hits[0].snippet
                    assert actual.hits[0].group_members

            # Direct hybrid search keeps its all-candidate contract, and
            # explicit caller usage remains authoritative on any page.
            rank = search.hybrid_search(store, e, "report mode:exhaustive", limit=6000, fuzzy_fast=False)
            assert len(rank) == 6000
            custom = {ids[-1]: (50, 1800000000.0)}
            with patch.object(search, "_rank", side_effect=unbounded):
                expected = search.search_page(
                    store, e, "report mode:exhaustive", sort="best", usage=custom, fuzzy_fast=False,
                )
            assert search.search_page(
                store, e, "report mode:exhaustive", sort="best", usage=custom, fuzzy_fast=False,
            ) == expected


def test_bounded_content_pages_preserve_matches_and_numeric_supplement(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_QUERY_PLAN", "0")
    monkeypatch.setenv("AUTOFIND_CONTENT_RECALL", "1")
    e = HashingEmbedder()
    with Store(tmp_path / "content.db", e.name, e.dim, ram_bm25=False) as store:
        for i in range(4600):
            fid = store.upsert_file(str(tmp_path / f"report-{i}.txt"), 50 + i % 17, 100000 + i, str(i), "text")
            store.replace_chunks(fid, ["invoice project report"])
        store.commit()
        original = search._rank
        def unbounded(*args, **kwargs):
            kwargs["listing_keep"] = None
            return original(*args, **kwargs)

        with patch.object(search.time, "time", return_value=1800000000.0):
            for sort, group, offset, numeric in (
                ("name", True, 0, False), ("best", True, 0, False),
                ("newest", False, 120, False), ("name", False, 120, True),
            ):
                query = "content:invoice mode:exhaustive" + (" size:>40b" if numeric else "")
                kwargs = {"sort": sort, "group": group, "offset": offset, "limit": 20, "fuzzy_fast": False}
                with patch.object(search, "_rank", side_effect=unbounded):
                    expected = search.search_page(store, e, query, **kwargs)
                with patch.object(search, "finalize_score", wraps=search.finalize_score) as score:
                    actual = search.search_page(store, e, query, **kwargs)
                assert actual == expected
                assert actual.total == 4600
                assert all(hit.snippet for hit in actual.hits)
                if numeric or sort == "best":
                    assert score.call_count == 4600
                else:
                    assert score.call_count <= (search.GROUP_WINDOW if group else 0) + offset + 20
