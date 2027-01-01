"""Broad ranked pages hydrate image evidence only where grouping or display needs it."""
from unittest.mock import patch

from core import search
from core.embed import HashingEmbedder
from core.store import Store


def test_ranked_image_hydration_matches_eager_grouped_and_deep_pages(tmp_path):
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim, ram_bm25=False) as store:
        for i in range(550):
            # Two real burst neighbours at the newest edge; all remaining
            # images occupy distinct folders, so grouping cannot change them.
            directory = tmp_path / ("burst" if i >= 548 else f"dir{i}")
            path = str(directory / f"capture-{i}.png")
            mtime = 100000 + i
            fid = store.upsert_file(path, 1024 + i, mtime, str(i), "image")
            store.upsert_image(
                path, fid, str(i), 1280, 960, 1024 + i, mtime,
                None, "invoice monthly report", "test", None, 12345,
            )
            store.replace_chunks(fid, ["invoice monthly report screenshot"])
        store.commit()
        real_rank = search._rank
        real_meta = store.image_meta

        def eager(*args, **kwargs):
            kwargs.pop("deferred_image_ids", None)
            return real_rank(*args, **kwargs)

        for group, offset, sort in (
            (True, 0, "newest"), (True, 530, "newest"),
            (False, 530, "name"), (False, 0, "best"),
        ):
            kwargs = {"limit": 10, "offset": offset, "sort": sort, "group": group, "fuzzy_fast": False}
            query = "invoice mode:exhaustive"
            with patch.object(search, "_rank", side_effect=eager):
                reference = search.search_page(store, e, query, **kwargs)
            requested = set()

            def tracked(ids, *, requested=requested):
                ids = list(ids)
                assert not requested.intersection(ids)
                requested.update(ids)
                return real_meta(ids)

            with patch.object(store, "image_meta", side_effect=tracked):
                result = search.search_page(store, e, query, **kwargs)
            assert result == reference
            assert len(requested) <= (search.GROUP_WINDOW if group else 0) + kwargs["limit"]
            assert all(hit.width == 1280 and hit.height == 960 and hit.snippet for hit in result.hits)
            if group:
                assert reference.collapsed == 1
                if offset == 0:
                    assert result.hits[0].group_reason == "burst"

        # Direct hybrid_search never receives the deferred-image set and
        # continues returning fully populated image evidence.
        hits = search.hybrid_search(store, e, "invoice mode:exhaustive", limit=550, fuzzy_fast=False)
        assert len(hits) == 550
        assert all(hit.width == 1280 and hit.phash == 12345 and hit.snippet for hit in hits)
