"""Grouped compact pages hydrate only visible hits without changing semantics."""
from dataclasses import asdict
from unittest.mock import PropertyMock, patch

from core import nameindex, search
from core.embed import HashingEmbedder
from core.listing_page import ListingSelection
from core.store import Store


def _fixture(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        for i in range(1650):
            if i < 300:
                path = tmp_path / f"a-report_v{i:03d}.txt"
                kind, digest = "text", f"v{i}"
            elif i < 600:
                path = tmp_path / f"copy{i:04d}" / "b-copy.txt"
                kind, digest = "text", "same"
            elif i < 1000:
                path = tmp_path / "screens" / f"shot{i:04d}.png"
                kind, digest = "image", f"shot{i}"
            else:
                kind = "image" if i % 3 == 0 else "text"
                path = tmp_path / f"z-unique{i:04d}.{'png' if kind == 'image' else 'txt'}"
                digest = f"u{i}"
            fid = w.upsert_file(str(path), 100 + i % 11, 1700000000 + i % 31, digest, kind)
            if i % 5 == 0:
                w.set_pin(fid, True)
            if kind == "image" and i % 7 != 0:
                # Close timestamps, same dimensions, identical blank-OCR hash:
                # the canonical screenshot grouping should absorb these rows.
                w.upsert_image(str(path), fid, digest, 1280, 720, 100+i%11,
                               1700000000+i%31, None, None, None, None, phash=123)
            if i%19 == 0:
                w.replace_chunks(fid, "word needle")
        w.conn.execute("INSERT INTO usage(file_id,opens,last_open) SELECT id, id%99, 12345 FROM files")
        w.commit()
    return db, e


def test_lazy_pages_same_groups_usage_and_images(tmp_path, monkeypatch):
    db, e = _fixture(tmp_path)
    reasons = set()
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
        for q in ("", "ext:txt", "type:image", "size:>105b", '-name:shot',
                  'in:"'+str(tmp_path / "screens")+'"', "-content:needle"):
            for sort in ("best", "largest", "oldest", "newest", "name"):
                for offset in (0, 1, 511, 512, 513, 1050, 5000):
                    kwargs = {"sort": sort, "offset": offset, "limit": 17, "group": True}
                    monkeypatch.setenv("AUTOFIND_LAZY_LISTING_PAGE", "0")
                    expected = search.search_page(r, e, q, **kwargs)
                    monkeypatch.setenv("AUTOFIND_LAZY_LISTING_PAGE", "1")
                    actual = search.search_page(r, e, q, **kwargs)
                    assert asdict(actual) == asdict(expected), (q, sort, offset)
                    assert actual.next_offset == expected.next_offset
                    reasons.update(hit.group_reason for hit in actual.hits if hit.group_size > 1)
        assert {"version", "copy", "burst"} <= reasons
    nameindex.NAME_CACHE.clear()


def test_lazy_materialization_limits_personal_rows_and_does_not_repeat_image_meta(tmp_path, monkeypatch):
    db, e = _fixture(tmp_path)
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
        use, pins, images = r.usage_for, r.pinned_ids, r.image_meta
        use_calls, pin_calls, image_calls = [], [], []

        def track_use(ids):
            ids = list(ids)
            use_calls.append(ids)
            return use(ids)

        def track_pins(ids=None):
            pin_calls.append(None if ids is None else list(ids))
            return pins(ids)

        def track_images(ids):
            ids = list(ids)
            image_calls.append(ids)
            return images(ids)

        kwargs = {"sort": "name", "offset": 0, "limit": 17, "group": True}
        monkeypatch.setenv("AUTOFIND_LAZY_LISTING_PAGE", "0")
        expected = search.search_page(r, e, "type:image", **kwargs)
        monkeypatch.setenv("AUTOFIND_LAZY_LISTING_PAGE", "1")
        with patch.object(r, "usage_for", track_use), patch.object(r, "pinned_ids", track_pins), \
             patch.object(r, "image_meta", track_images), \
             patch.object(search, "_materialize_listing_page", wraps=search._materialize_listing_page) as lazy:
            page = search.search_page(r, e, "type:image", **kwargs)
        assert page == expected
        assert lazy.call_count == 1
        visible = {h.file_id for h in page.hits}
        assert len(use_calls) == len(pin_calls) == 1
        assert set(use_calls[0]) == set(pin_calls[0]) == visible
        assert len(use_calls[0]) <= 17
        queried = [fid for call in image_calls for fid in call]
        assert len(queried) == len(set(queried))  # representative metadata not reread

        # No grouping, small result set and unsliced hybrid rank still use the
        # canonical materializer, even with the experimental flag on.
        index = nameindex.load(r)
        assert not isinstance(search._listing_hits_for_positions(r, index, range(50), 50, (512, 0)),
                              ListingSelection)
        # Sealed profiles retain the eager path. Mock just the state guard;
        # never construct a falsely sealed on-disk database.
        with patch.object(Store, "sealed", new_callable=PropertyMock, return_value=True):
            assert not isinstance(search._listing_hits_for_positions(r, index, range(512), 512, (512, 0)),
                                  ListingSelection)
        with patch.object(search, "_materialize_listing_page", side_effect=AssertionError("unexpected lazy")):
            assert search.search_page(r, e, "type:image", sort="name", limit=17, group=False).hits
            assert search.hybrid_search(r, e, "ext:txt", limit=17)
    with Store(db, e.name, e.dim, ram_bm25=False) as writer:
        index = nameindex.load(writer)
        assert not isinstance(search._listing_hits_for_positions(writer, index, range(512), 512, (512, 0)),
                              ListingSelection)
    nameindex.NAME_CACHE.clear()


def test_empty_page_after_deep_skip_is_exact(tmp_path, monkeypatch):
    db, e = _fixture(tmp_path)
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
        for offset in (600, 800, 2000, 99999):
            for limit in (0, 17):
                kwargs = {"sort": "best", "offset": offset, "limit": limit}
                monkeypatch.setenv("AUTOFIND_LAZY_LISTING_PAGE", "0")
                expected = search.search_page(r, e, "type:text", **kwargs)
                monkeypatch.setenv("AUTOFIND_LAZY_LISTING_PAGE", "1")
                assert search.search_page(r, e, "type:text", **kwargs) == expected
    nameindex.NAME_CACHE.clear()
