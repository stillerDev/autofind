"""Fresh packed references are atomic and leave conflict/legacy paths intact."""
import sqlite3
from datetime import date
from unittest.mock import patch

import pytest

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_extract import _extract_text_job
from core.index_persist import store_prepared
from core.index_stats import IndexStats
from core.scanner import FileEntry
from core.store import Store


def prepared(path, config, embedder):
    stamp = path.stat()
    entry = FileEntry(str(path), stamp.st_size, stamp.st_mtime, "text")
    payload = _extract_text_job(entry, config, embedder=embedder)
    payload = payload.payload if hasattr(payload, "payload") else payload
    assert payload["packed"] and payload["spans"]
    return entry, payload


@pytest.mark.parametrize("doc_date", [None, "2026-03-17", "unknown"])
def test_fresh_reference_skips_update_and_stores_date_receipt(tmp_path, doc_date):
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    e = HashingEmbedder()
    p = tmp_path / "fresh.txt"
    p.write_text("new searchable text " * 20)
    entry, payload = prepared(p, config, e)
    if doc_date == "unknown":
        payload.pop("doc_date", None)
    else:
        payload["doc_date"] = doc_date
    with Store(config.db_path, e.name, e.dim) as store:
        store.mark_new(entry.path)
        with patch.object(store, "_set_text_reference", side_effect=AssertionError("unnecessary write")):
            assert store_prepared(entry, payload, store, IndexStats(), False) == "index"
        store.commit()
        fid = store.get_file(entry.path)["id"]
        row = store.conn.execute("SELECT text_hash,doc_date,doc_date_checked_year,doc_date_checked_hash FROM file_rows WHERE id=?", (fid,)).fetchone()
        assert row[0] == payload["packed"][0]
        expected = (None, date.today().year, row[0]) if doc_date is None else (None if doc_date == "unknown" else doc_date, 0, None)
        assert tuple(row)[1:] == expected
        assert "searchable" in store.file_text(fid)
        assert store.bm25("searchable", 10)


def test_conflicting_hint_preserves_id_and_replaces_reference(tmp_path):
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    e = HashingEmbedder()
    p = tmp_path / "fresh.txt"
    p.write_text("new searchable text " * 20)
    entry, payload = prepared(p, config, e)
    with Store(config.db_path, e.name, e.dim) as store:
        fid = store.upsert_file(entry.path, 10, 1, b"old hash", "text")
        store.replace_chunks(fid, "oldtoken", doc_date="2025-03-12")
        store.set_note(fid, "keep me")
        store.set_pin(fid, True)
        store.commit()
        store.mark_new(entry.path)
        stats = IndexStats()
        assert store_prepared(entry, payload, store, stats, False) == "index"
        store.commit()
        row = store.get_file(entry.path)
        assert row["id"] == fid and row["text_hash"] == payload["packed"][0]
        assert store.notes_for([fid]) == {fid: "keep me"} and fid in store.pinned_ids()
        assert not store.bm25("oldtoken", 10) and store.bm25("searchable", 10)


def test_fresh_reference_rolls_back_if_chunk_insert_fails(tmp_path):
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    e = HashingEmbedder()
    p = tmp_path / "fresh.txt"
    p.write_text("new searchable text " * 20)
    entry, payload = prepared(p, config, e)
    with Store(config.db_path, e.name, e.dim) as store:
        store.conn.execute("CREATE TRIGGER reject_chunks BEFORE INSERT ON chunks BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END")
        store.commit()
        store.mark_new(entry.path)
        stats = IndexStats()
        with pytest.raises(sqlite3.IntegrityError, match="synthetic write failure"):
            store_prepared(entry, payload, store, stats, False)
        store.commit()
        assert store.get_file(entry.path) is None
        assert store.conn.execute("SELECT COUNT(*) FROM file_texts").fetchone()[0] == 0
        assert stats.indexed == stats.chunks == 0 and not store.is_new(entry.path)
