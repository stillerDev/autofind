"""Broad chunk ranking can collapse SQL metadata without losing evidence."""
import random
import sqlite3
from unittest.mock import patch

import pytest

from core import search
from core.embed import HashingEmbedder
from core.store import Store


@pytest.fixture
def store_and_ids(tmp_path):
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim, ram_bm25=False) as store:
        for i in range(50):
            chunks = [f"invoice project doc{i} section{j} " + ("report " * (1 + j % 4))
                      for j in range(50)]
            store.replace_chunks(
                store.upsert_file(str(tmp_path / f"file{i}.txt"), 100+i, i, f"hash{i}", "text"),
                chunks,
            )
        store.commit()
        ids = [row[0] for row in store.conn.execute("SELECT id FROM chunks")]
        random.Random(23).shuffle(ids)
        ids = [ids[19], 999999, *ids, ids[19], ids[4]]
        yield store, e, ids


def expected_rows(store, ids, include_text):
    all_rows = store.chunk_rows(ids, include_text=include_text)
    seen = set()
    expected = {}
    for chunk_id in ids:
        row = all_rows.get(chunk_id)
        if row is not None and row["file_id"] not in seen:
            seen.add(row["file_id"])
            expected[chunk_id] = row
    return expected


@pytest.mark.parametrize("include_text", [True, False])
@pytest.mark.parametrize("count", [16, 200, 2000])
def test_first_rank_per_file_matches_reference(store_and_ids, include_text, count):
    store, _e, ids = store_and_ids
    ids = ids[:count]
    expected = expected_rows(store, ids, include_text)
    assert store.chunk_rows(ids, include_text=include_text, first_per_file=True) == expected

    connection = store.conn

    class NoJSON:
        def execute(self, sql, args=()):
            if "json_each" in sql:
                raise sqlite3.OperationalError("no such table: json_each")
            return connection.execute(sql, args)

    with patch.object(store, "conn", NoJSON()):
        assert store.chunk_rows(ids, include_text=include_text, first_per_file=True) == expected


def test_rank_collapse_crosses_batches_and_preserves_page(store_and_ids):
    store, e, ids = store_and_ids
    results = [(cid, 1.0 / (i + 1)) for i, cid in enumerate(ids)]
    old = Store.chunk_rows

    def baseline(self, ids, *, include_text=True, first_per_file=False, skip_file_ids=None):
        return old(self, ids, include_text=include_text, first_per_file=False)

    for include_text in (True, False):
        with patch.object(Store, "chunk_rows", baseline):
            expected = search._files_from_chunks(store, results, include_text=include_text)
        assert search._files_from_chunks(store, results, include_text=include_text) == expected
    for q in (
        "invoice mode:exhaustive", '"invoice project" mode:exhaustive',
        "content:invoice mode:exhaustive", "invoice -content:unmatched mode:exhaustive",
        "invoice", "notexistzzqq",
    ):
        for offset in (0, 7):
            with patch.object(Store, "chunk_rows", baseline):
                expected = search.search_page(store, e, q, limit=12, offset=offset)
            assert search.search_page(store, e, q, limit=12, offset=offset) == expected

@pytest.mark.parametrize("stream", ["0", "1"])
def test_cross_batch_files_are_not_rehydrated_after_first_rank(store_and_ids, monkeypatch, stream):
    monkeypatch.setenv("AUTOFIND_STREAM_CHUNK_SNIPPETS", stream)
    store, _e, ids = store_and_ids
    results = [(cid, 1.0 / (i + 1)) for i, cid in enumerate(ids)]
    expected = expected_rows(store, ids, True)
    expected_order = [int(row["file_id"]) for row in expected.values()]
    expected_best = {int(row["file_id"]): row for row in expected.values()}
    real_text_rows = store.text_rows
    calls = []

    def tracked(hashes):
        hashes = set(hashes)
        calls.append(hashes)
        return real_text_rows(hashes)

    real_stream = store._stream_chunk_snippets

    def tracked_stream(rows, out):
        calls.append({row["text_hash"] for row in rows})
        return real_stream(rows, out)

    target, tracker = ("_stream_chunk_snippets", tracked_stream) if stream == "1" else ("text_rows", tracked)
    with patch.object(store, target, side_effect=tracker):
        assert search._files_from_chunks(store, results) == (expected_order, expected_best)
    assert len(calls) >= 2
    # This fixture has distinct content per file and the first randomized
    # batch covers all files: later chunks must not fetch those texts again.
    seen_hashes = set()
    for hashes in calls:
        assert not seen_hashes.intersection(hashes)
        seen_hashes.update(hashes)
    assert len(seen_hashes) == len(expected_order)

    skipped = set(expected_order[:10])
    filtered = {cid: row for cid, row in expected.items() if row["file_id"] not in skipped}
    assert store.chunk_rows(ids, first_per_file=True, skip_file_ids=skipped) == filtered

def test_guarded_sql_exclusion_matches_ranked_rows_and_fallback(tmp_path):
    e = HashingEmbedder()
    with Store(tmp_path / "exclude.db", e.name, e.dim, ram_bm25=False) as store:
        files = []
        for i in range(80):
            fid = store.upsert_file(str(tmp_path / f"report{i}.txt"), 100, i, str(i), "text")
            files.append(fid)
            store.replace_chunks(fid, [f"invoice project {i} part {j}" for j in range(5)], None)
        store.commit()
        ids = [row[0] for row in store.conn.execute("SELECT id FROM chunks")]
        random.Random(127).shuffle(ids)
        ids = [ids[4], *ids, ids[4], 999999]
        excluded = set(files[:64]) | {-(1 << 64), 1 << 64}
        expected = {
            cid: row for cid, row in expected_rows(store, ids, True).items()
            if row["file_id"] not in excluded
        }
        original = store.conn
        statements = []

        class SpyConnection:
            def execute(self, sql, args=()):
                statements.append(sql)
                return original.execute(sql, args)

        with patch.object(store, "conn", SpyConnection()):
            assert store.chunk_rows(ids, first_per_file=True, skip_file_ids=excluded) == expected
        assert any("NOT IN (SELECT value FROM json_each(?))" in sql for sql in statements)

        class NoJSON:
            def execute(self, sql, args=()):
                if "json_each" in sql:
                    raise sqlite3.OperationalError("no such table: json_each")
                return original.execute(sql, args)

        with patch.object(store, "conn", NoJSON()):
            assert store.chunk_rows(ids, first_per_file=True, skip_file_ids=excluded) == expected

        # A large seen set relative to this batch may be entirely disjoint.
        # It keeps the old SQL path and the exact Python exclusion.
        statements.clear()
        excluded = set(range(10000, 11000))
        with patch.object(store, "conn", SpyConnection()):
            assert store.chunk_rows(ids, first_per_file=True, skip_file_ids=excluded) == expected_rows(store, ids, True)
        assert not any("NOT IN (SELECT value FROM json_each(?))" in sql for sql in statements)
