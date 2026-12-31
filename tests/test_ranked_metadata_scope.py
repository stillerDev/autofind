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
