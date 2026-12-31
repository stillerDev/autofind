from datetime import date
from unittest.mock import patch

import pytest

from core import indexer
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_results import FileResult
from core.store import Store


@pytest.mark.parametrize("workers", [1, 2])
def test_prepared_document_records_negative_date_receipt_without_backfill(tmp_path, workers):
    e = HashingEmbedder()
    c = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    root = tmp_path / "corpus"
    root.mkdir()
    p = root / "nodate.txt"
    p.write_text("A synthetic document with no date at all. " * 7, encoding="utf-8")
    with Store(c.db_path, e.name, e.dim) as store:
        with patch.object(store, "chunk_heads", wraps=store.chunk_heads) as header_read:
            stats = indexer.run_index([root], c, store, e, workers=workers)
        assert stats.indexed == 1
        assert header_read.call_count == 0
        fid = store.get_file(str(p))["id"]
        row = store.conn.execute(
            "SELECT doc_date,doc_date_checked_year,doc_date_checked_hash,text_hash FROM file_rows WHERE id=?",
            (fid,),
        ).fetchone()
        assert row[0] is None and row[1] == date.today().year and row[2] == row[3]
        # Force reindex keeps the receipt consistent even when bytes change.
        p.write_text("Another synthetic document without dates. " * 8, encoding="utf-8")
        indexer.index_single(store, e, p, c)
        new = store.conn.execute(
            "SELECT doc_date,doc_date_checked_year,doc_date_checked_hash,text_hash FROM file_rows WHERE id=?",
            (fid,),
        ).fetchone()
        assert new[0] is None and new[1] == date.today().year and new[2] == new[3] != row[3]
        assert store.pending_doc_date_rows() == []


@pytest.mark.parametrize("bad", [
    FileResult.failed("simulated failure"),
    {"status": "undecodable", "digest": b"not the old digest"},
    {"status": "error", "error": "simulated worker error"},
    {"status": "same-content", "digest": b"not the old digest"},
    None,
])
def test_forced_reindex_rejects_bad_prepared_outcome(tmp_path, bad):
    e = HashingEmbedder()
    c = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    root = tmp_path / "corpus"
    root.mkdir()
    p = root / "old.txt"
    p.write_text("original valid document " * 8, encoding="utf-8")
    with Store(c.db_path, e.name, e.dim) as store:
        indexer.run_index([root], c, store, e, workers=1)
        old = store.get_file(str(p))
        original_text = store.file_text(old["id"])
        store.set_note(old["id"], "keep note")
        store.set_pin(old["id"], True)
        store.commit()
        p.write_text("changed source document with synthetic parser failure " * 8, encoding="utf-8")
        with patch.object(indexer, "_extract_text_job", return_value=bad), pytest.raises(ValueError):
            indexer.index_single(store, e, p, c)
        assert not store.conn.in_transaction
        assert store.get_file(str(p))["sha256"] == old["sha256"]
        assert store.file_text(old["id"]) == original_text
        assert store.notes_for([old["id"]]) == {old["id"]: "keep note"}
        assert old["id"] in store.pinned_ids()


def test_successful_empty_force_reindex_clears_text_but_keeps_id(tmp_path):
    e = HashingEmbedder()
    c = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    root = tmp_path / "corpus"
    root.mkdir()
    p = root / "empty.txt"
    p.write_text("original valid document " * 6, encoding="utf-8")
    with Store(c.db_path, e.name, e.dim) as store:
        indexer.run_index([root], c, store, e, workers=1)
        fid = store.get_file(str(p))["id"]
        store.set_note(fid, "keep")
        store.commit()
        p.write_text(" " * 64, encoding="utf-8")
        assert indexer.index_single(store, e, p, c) == 0
        assert store.get_file(str(p))["id"] == fid
        assert store.file_text(fid) == ""
        assert store.notes_for([fid]) == {fid: "keep"}
