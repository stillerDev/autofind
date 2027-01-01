"""Canonical ranked metadata reads happen after already-established folder admission."""

from pathlib import Path
from unittest.mock import patch

from core import search
from core.embed import HashingEmbedder
from core.store import Store


def test_ranked_metadata_reads_only_admitted_folder_and_keeps_canonical_path_check(tmp_path, monkeypatch):
    e = HashingEmbedder()
    inside = tmp_path / "inside"
    outside = tmp_path / "outside"
    with Store(tmp_path / "index.db", e.name, e.dim, ram_bm25=False) as store:
        good = set()
        bad = set()
        for i in range(600):
            directory = inside if i < 20 else outside
            fid = store.upsert_file(str(directory / f"report-{i}.txt"), 10 + i, 100 + i, str(i), "text")
            (good if i < 20 else bad).add(fid)
        store.commit()
        first = next(iter(good))
        full = store.file_rows_by_ids([first])
        slim = store.file_rows_by_ids([first], include_name=False)
        assert tuple(slim[0].keys()) == ("id", "path", "kind", "size", "mtime")
        assert all(full[0][key] == slim[0][key] for key in slim[0].keys())
        assert full[0]["name"] == Path(slim[0]["path"]).name

        query = f'report in:"{inside}" mode:exhaustive'
        for scope in ("0", "1"):
            monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", scope)
            monkeypatch.setenv("AUTOFIND_QUERY_PLAN", scope)
            requested = set()
            real_lookup = store.file_rows_by_ids

            def tracked(ids, *, requested=requested, real_lookup=real_lookup, **kwargs):
                ids = list(ids)
                requested.update(ids)
                assert kwargs == {"include_name": False}
                return real_lookup(ids, **kwargs)

            with patch.object(store, "file_rows_by_ids", side_effect=tracked):
                page = search.search_page(store, e, query, limit=50, group=False, fuzzy_fast=False)
            assert {h.file_id for h in page.hits} == good
            assert page.total == len(good) and page.facets == {"text": len(good)}
            assert requested == good

        # A stale or conservative scope set cannot substitute for canonical
        # row checking: the indexed outside path is still rejected.
        monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "0")
        monkeypatch.setenv("AUTOFIND_QUERY_PLAN", "0")
        with patch.object(search, "scoped_file_ids", return_value=good | {next(iter(bad))}):
            page = search.search_page(store, e, query, limit=50, group=False, fuzzy_fast=False)
        assert {h.file_id for h in page.hits} == good


def test_plain_ranked_candidates_keep_canonical_row_presence_and_filter_fallback(tmp_path):
    from core.query import ParsedQuery, understand

    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim, ram_bm25=False) as store:
        first = store.upsert_file(str(tmp_path / "report-first.txt"), 10, 100, "a", "text")
        second = store.upsert_file(str(tmp_path / "report-second.txt"), 20, 200, "b", "text")
        store.commit()
        real_lookup = store.file_rows_by_ids

        # Stale name-index nomination without canonical metadata is excluded.
        def missing_first(ids, **kwargs):
            return real_lookup([fid for fid in ids if fid != first], **kwargs)

        with patch.object(store, "file_rows_by_ids", side_effect=missing_first):
            page = search.search_page(store, e, "report", limit=10, group=False, fuzzy_fast=False)
        assert [hit.file_id for hit in page.hits] == [second]
        assert page.total == 1 and page.facets == {"text": 1}

        # A plain query needs no per-row metadata predicate, but an explicit
        # age boundary and filename filters still run the canonical predicate.
        with patch.object(ParsedQuery, "matches", side_effect=AssertionError("unnecessary predicate")):
            plain = search.search_page(store, e, "report", limit=10, group=False, fuzzy_fast=False)
        assert {hit.file_id for hit in plain.hits} == {first, second}
        assert plain.facets == {"text": 2}
        recent = search.hybrid_search(store, e, "report", since=150, fuzzy_fast=False)
        assert [hit.file_id for hit in recent] == [second]
        filtered = search.search_page(store, e, "report name:first", limit=10, group=False, fuzzy_fast=False)
        assert [hit.file_id for hit in filtered.hits] == [first]

        # A caller-supplied subclass may override the predicate even when
        # the standard ParsedQuery has no metadata filters.
        class CustomQuery(ParsedQuery):
            def matches(self, path, *args, **kwargs):
                return path.endswith("second.txt")

        custom = CustomQuery(terms=understand("report").terms)
        assert [hit.file_id for hit in search.hybrid_search(
            store, e, custom, fuzzy_fast=False,
        )] == [second]



def test_docdate_hydration_uses_canonical_name_metadata_and_chunk_fallback(tmp_path):
    from core.query import Range, understand

    e = HashingEmbedder()
    db = tmp_path / "dates.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        name_only = w.upsert_file(str(tmp_path / "invoice-name.txt"), 100, 1, "name", "text")
        chunk_only = w.upsert_file(str(tmp_path / "memo.txt"), 100, 1, "chunk", "text")
        old = w.upsert_file(str(tmp_path / "invoice-old.txt"), 100, 1, "old", "text")
        recent = w.upsert_file(str(tmp_path / "invoice-recent.txt"), 100, 1800000000, "recent", "text")
        w.replace_chunks(chunk_only, "invoice payment record")
        w.set_doc_date(name_only, "2025-01-01")
        w.set_doc_date(chunk_only, "2025-02-01")
        w.set_doc_date(old, "2020-01-01")
        w.commit()
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
        parsed = understand("invoice mode:exhaustive")
        parsed.modified = Range(1700000000, None)
        seen = []
        original = r.doc_dates
        def tracked(ids):
            seen.extend(ids)
            return original(ids)
        with patch.object(r, "doc_dates", side_effect=tracked):
            page = search.search_page(r, e, parsed, parsed=parsed, doc_dates=True,
                                      sort="name", limit=20, fuzzy_fast=False, group=False)
        assert {hit.file_id for hit in page.hits} == {name_only, chunk_only, recent}
        assert seen == [chunk_only]
        row = r.file_rows_by_ids([name_only], include_name=False, include_doc_date=True)[0]
        assert row["doc_date"] == "2025-01-01"
        assert "doc_date" not in r.file_rows_by_ids([name_only], include_name=False)[0].keys()
        assert old not in {hit.file_id for hit in page.hits}
