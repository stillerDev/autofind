"""Regression: grouping cannot move rows between paginated pages."""

from dataclasses import asdict
from unittest.mock import patch

from core import nameindex, search
from core.embed import HashingEmbedder
from core.search import search_page
from core.store import Store


def test_large_grouped_listing_stable_paging(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer:
        for i in range(700):
            writer.upsert_file(str(tmp_path / f"report_v{i:03d}.txt"), 100, i, f"v{i}", "text")
        for i in range(900):
            writer.upsert_file(str(tmp_path / f"unique{i:03d}.txt"), 100, i, f"u{i}", "text")
        writer.commit()
    with Store(db, e.name, e.dim, readonly=True) as reader:
        for sort, grouped in (
            ("name", True),
            ("newest", True),
            ("oldest", True),
            ("largest", True),
            ("name", False),
        ):
            query = f'type:text in:"{tmp_path}"'
            offset = 0
            all_ids = []
            all_names = []
            raw_ids = set()
            totals = set()
            collapsed = set()
            first = search_page(reader, e, query, sort=sort, limit=50, group=grouped)
            smaller = search_page(reader, e, query, sort=sort, limit=13, group=grouped)
            assert [h.file_id for h in first.hits[:13]] == [h.file_id for h in smaller.hits]
            assert first.total == smaller.total
            pages = 0
            while True:
                page = search_page(
                    reader,
                    e,
                    query,
                    sort=sort,
                    offset=offset,
                    limit=13 if pages % 2 else 50,
                    group=grouped,
                )
                pages += 1
                totals.add(page.total)
                collapsed.add(page.collapsed)
                assert page.facets == {"text": 1600}
                for hit in page.hits:
                    all_ids.append(hit.file_id)
                    all_names.append(hit.name)
                    raw_ids.add(hit.file_id)
                    raw_ids.update(hit.group_members)
                if page.next_offset is None:
                    assert offset + len(page.hits) == page.total
                    break
                assert page.next_offset > offset
                offset = page.next_offset
            assert totals == {first.total}
            assert collapsed == {first.collapsed}
            assert len(set(all_ids)) == len(all_ids) == first.total
            assert len(raw_ids) == 1600
            assert len([name for name in all_names if name.startswith("unique")]) == 900
            if sort == "name" and grouped:
                assert totals == {1089}
                assert collapsed == {511}
            elif not grouped:
                assert totals == {1600} and collapsed == {0}
    nameindex.NAME_CACHE.clear()


def test_small_grouped_listing_keeps_version_groups(tmp_path):
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim) as writer:
        for i, n in enumerate(("report.txt", "report_v2.txt", "report_final.txt", "unique.txt")):
            writer.upsert_file(str(tmp_path / n), 10, i, str(i), "text")
        writer.commit()
        first = search_page(writer, e, "type:text", sort="name", limit=1)
        second = search_page(writer, e, "type:text", sort="name", limit=1, offset=1)
        assert first.total == second.total == 2
        assert first.collapsed == second.collapsed == 2
        assert first.hits[0].group_size == 3
        assert second.hits[0].name == "unique.txt"
    nameindex.NAME_CACHE.clear()

def test_deep_targeted_materialization_keeps_groups_and_metadata(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        for i in range(2200):
            if i < 700:
                path = tmp_path / f"a-report_v{i:03d}.txt"
                kind = "text"
                digest = f"v{i}"
            elif i < 1100:
                path = tmp_path / f"copy{i:04d}" / "b-copy.txt"
                kind = "text"
                digest = "same"
            else:
                kind = "image" if i % 3 == 0 else "text"
                path = tmp_path / f"z-unique{i:04d}.{'png' if kind == 'image' else 'txt'}"
                digest = f"u{i}"
            fid = w.upsert_file(str(path), 100 + i % 11, i % 31, digest, kind)
            if i % 11 == 0:
                w.set_pin(fid, True)
            if kind == "image":
                w.upsert_image(str(path), fid, digest, 800 + i % 7, 600 + i % 3,
                               100 + i % 11, i % 31, None, None, None, None, phash=i)
        w.conn.execute("INSERT INTO usage(file_id,opens,last_open) SELECT id, id%99, 12345 FROM files")
        w.commit()
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
        materialize = search._listing_hits_for_positions

        def reference(store, index, positions, total, skip=None):
            return materialize(store, index, positions, total, None)

        usage = r.usage_for

        for sort in ("name", "newest", "oldest", "largest"):
            for group in (True, False):
                for offset in (0, 511, 512, 513, 900, 1700, 3000):
                    for query in ("", "type:text", "type:image", "size:>105b"):
                        kwargs = {"group": group, "offset": offset, "limit": 17, "sort": sort}
                        with patch.object(search, "_listing_hits_for_positions", reference):
                            expected = search.search_page(r, e, query, **kwargs)
                        counts = []

                        def count_ids(ids, counts=counts):
                            ids = list(ids)
                            counts.append(len(ids))
                            return usage(ids)

                        with patch.object(r, "usage_for", count_ids):
                            actual = search.search_page(r, e, query, **kwargs)
                        assert asdict(actual) == asdict(expected), (query, sort, group, offset)
                        assert actual.next_offset == expected.next_offset
                        if offset >= 513 and counts:
                            assert counts[0] <= (2 * search.GROUP_WINDOW + 17 if group else 17)
    nameindex.NAME_CACHE.clear()
