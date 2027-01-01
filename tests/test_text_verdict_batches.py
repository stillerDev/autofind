"""Text-only broad filters reuse only same-snapshot plaintext verdicts."""
import sqlite3
from unittest.mock import PropertyMock, patch

from core import search
from core import store as storemod
from core.embed import HashingEmbedder
from core.store import Store


def test_broad_text_verdicts_share_canonical_copy_rows_and_preserve_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_RAM_FILTER", "0")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    ids = []
    docs = ("invoice alpha beta", "invoice beta alpha", "report \u041e\u0442\u0447\u0435\u0442", "")
    with Store(db, e.name, e.dim, ram_bm25=False) as writer:
        for i in range(2400):
            fid = writer.upsert_file(str(tmp_path / f"invoice project {i}.txt"), 10, i, str(i), "text")
            ids.append(fid)
            if docs[i % len(docs)]:
                writer.replace_chunks(fid, [docs[i % len(docs)]])
        writer.commit()
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as reader:
        selected = [*ids, 999999, ids[0]]
        for predicate in (
            lambda text: "invoice" not in text.lower(),
            lambda text: "invoice" in text.lower(),
            lambda text: search.phrase_words_in_order(text, "invoice alpha"),
        ):
            expected = {fid for fid, text in reader.iter_file_texts(selected) if predicate(text)}
            with patch.object(storemod, "_row_text", wraps=storemod._row_text) as decode:
                assert set(reader.iter_matching_file_ids(selected, predicate)) == expected
            # At most the three distinct stored texts in each of two batches.
            assert decode.call_count <= 6

            # Lower-variable SQLite connections remain bounded.
            limit = reader.conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 100)
            try:
                assert set(reader.iter_matching_file_ids(selected, predicate)) == expected
            finally:
                reader.conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)
            # Sealed-mode readers retain canonical per-file decoding.
            with patch.object(Store, "sealed", new_callable=PropertyMock, return_value=True):
                with patch.object(reader, "iter_file_texts", wraps=reader.iter_file_texts) as fallback:
                    assert set(reader.iter_matching_file_ids(selected, predicate)) == expected
                    fallback.assert_called_once()

        def per_file(ids, predicate):
            return (fid for fid, text in reader.iter_file_texts(ids) if predicate(text))
        with patch.object(search.time, "time", return_value=1800000000.0):
            for query in (
                "-content:invoice", "-content:missing", '-"invoice alpha"',
                "invoice -content:missing mode:exhaustive",
                "content:invoice mode:exhaustive",
            ):
                with patch.object(reader, "iter_matching_file_ids", side_effect=per_file):
                    expected = search.search_page(reader, e, query, sort="newest", fuzzy_fast=False)
                assert search.search_page(reader, e, query, sort="newest", fuzzy_fast=False) == expected
            # Any-field quoted phrases can be satisfied by a path even when
            # the same stored text is shared with another filename.
            with patch.object(reader, "iter_matching_file_ids", side_effect=AssertionError("path predicate")):
                page = search.search_page(reader, e, '"invoice project" mode:exhaustive', fuzzy_fast=False)
                assert page.total == 2400



def test_positive_text_verdict_skips_missing_reference_without_excluding_blank_matches(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_RAM_FILTER", "0")
    e = HashingEmbedder()
    db = tmp_path / "positive.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        ids = []
        for i in range(600):
            fid = w.upsert_file(str(tmp_path / f"name-{i}.txt"), 100, i, str(i), "text")
            ids.append(fid)
            if i % 6 == 0:
                w.replace_chunks(fid, "invoice payment")
            elif i % 6 == 1:
                w.replace_chunks(fid, "report only")
            elif i % 6 == 2:
                # A legacy dangling reference has canonical blank text.
                w.conn.execute("UPDATE file_rows SET text_hash=? WHERE id=?", (b"missing", fid))
        w.commit()
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
        queries = (lambda text: "invoice" in text.lower(), lambda text: "invoice" not in text.lower())
        for i, predicate in enumerate(queries):
            expected = {fid for fid, text in r.iter_file_texts(ids) if predicate(text)}
            trace = []
            r.conn.set_trace_callback(trace.append)
            try:
                actual = set(r.iter_matching_file_ids(ids, predicate))
            finally:
                r.conn.set_trace_callback(None)
            assert actual == expected
            statements = [sql for sql in trace if "SELECT f.id AS file_id" in sql]
            assert statements
            if i == 0:
                assert all("JOIN file_texts" in sql and "LEFT JOIN file_texts" not in sql
                           and "f.text_hash IS NOT NULL" in sql for sql in statements)
                assert actual == set(ids[::6])
            else:
                assert all("LEFT JOIN file_texts" in sql for sql in statements)
                assert set(ids[2::6]) <= actual
