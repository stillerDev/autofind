"""Guarded name-only metadata refresh preserves cleanup and cache boundaries."""
from __future__ import annotations

import sqlite3
from unittest.mock import patch

import numpy as np
import pytest

from core.store import Store


def revision(store):
    # Public reader: it flushes a deferred opt-in revision advance first, so
    # the same assertion holds with and without AUTOFIND_BATCH_CONTENT_REVISION.
    return store.get_meta("bm25_content_revision")


def clocks(store):
    if not store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='autofind_generation_v1'"
    ).fetchone():
        return None
    return tuple(store.conn.execute(
        "SELECT names,content,vectors,aux,personal,history FROM autofind_generation_v1"
    ).fetchone())


@pytest.mark.parametrize("generation", ["off", "v1", "v2"])
def test_name_only_fast_update_matches_original_revision_and_generation(tmp_path, monkeypatch, generation):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0" if generation == "off" else "1")
    monkeypatch.setenv("AUTOFIND_GENERATION_BATCH", "1" if generation == "v2" else "0")
    results = []
    path = str(tmp_path / "asset.mp4")
    for variant in ("baseline", "fast"):
        with Store(tmp_path / f"{variant}.db") as store:
            fid = store.record_name_only(path, 10, 1, "", "other", expect_new=True)
            text_id = store.upsert_file(str(tmp_path / "doc.txt"), 12, 1, b"text", "text")
            store.replace_chunks(text_id, "visibleword")
            store.conn.execute("INSERT INTO pins(file_id,added_at) VALUES(?,?)", (fid, 1))
            store.conn.execute("INSERT INTO notes(file_id,text,added_at) VALUES(?,?,?)", (fid, "keep", 1))
            store.commit()
            before = revision(store)
            prior_clock = clocks(store)
            if generation == "off":
                assert prior_clock is None
            else:
                assert prior_clock is not None
                assert store._generation_version == (2 if generation == "v2" else 1)
            prior_vec = store._vec_gen
            reader = sqlite3.connect(store.path)
            try:
                reader.execute("BEGIN")
                assert reader.execute("SELECT size FROM file_rows WHERE id=?", (fid,)).fetchone()[0] == 10
                with (
                    patch.object(store, "_refresh_empty_name_only", return_value=None)
                    if variant == "baseline" else patch.object(
                        store, "replace_chunks", side_effect=AssertionError("unexpected cleanup")
                    )
                ):
                    with store.file_savepoint():
                        assert store.record_name_only(path, 20, 2, "", "other") == fid
                        assert revision(store) != before
                        assert store._vec_gen == prior_vec + 1
                store.commit()
                assert reader.execute("SELECT size FROM file_rows WHERE id=?", (fid,)).fetchone()[0] == 10
                reader.commit()
                assert reader.execute("SELECT size FROM file_rows WHERE id=?", (fid,)).fetchone()[0] == 20
                row = store.conn.execute(
                    "SELECT size,mtime,sha256,kind,char_mask,text_hash,doc_date,doc_date_checked_year,"
                    "doc_date_checked_hash FROM file_rows WHERE id=?", (fid,),
                ).fetchone()
                postings = [
                    tuple(r) for r in store.conn.execute(
                        "SELECT rowid,bm25(chunks_fts) FROM chunks_fts WHERE chunks_fts MATCH 'visibleword'"
                    )
                ]
                after_clock = clocks(store)
                clock_delta = tuple(b-a for a,b in zip(prior_clock, after_clock, strict=True)) if prior_clock else None
                assert store.conn.execute("SELECT text FROM notes WHERE file_id=?", (fid,)).fetchone()[0] == "keep"
                assert store.conn.execute("SELECT 1 FROM pins WHERE file_id=?", (fid,)).fetchone()
                results.append((tuple(row),postings,clock_delta))
            finally:
                reader.close()
    assert results[0] == results[1]


def test_fused_update_falls_back_when_derived_data_or_receipt_exists(tmp_path):
    with Store(tmp_path / "index.db") as store:
        path = str(tmp_path / "asset.mp4")
        fid = store.upsert_file(path, 10, 1, b"old", "text")
        store.replace_chunks(fid, "obsoleteword", vectors=np.ones((1,384), dtype=np.float32))
        store.replace_symbols(fid, [("old", "function", 1, "old()")])
        store.conn.execute("INSERT INTO images(path,file_id,sha256) VALUES(?,?,?)", (path, fid, b"old"))
        store.conn.execute("INSERT INTO notes(file_id,text,added_at) VALUES(?,?,?)", (fid, "keep", 1))
        store.commit()
        assert store.record_name_only(path, 20, 2, "", "other") == fid
        for table in ("chunks", "file_vectors", "symbols", "images"):
            assert not store.conn.execute(f"SELECT 1 FROM {table} WHERE file_id=?", (fid,)).fetchone()
        assert not store.bm25("obsoleteword", 10)
        assert store.file_text(fid) == ""
        assert store.conn.execute("SELECT text FROM notes WHERE file_id=?", (fid,)).fetchone()[0] == "keep"
        store.commit()

        # A stale date receipt is also a reason to run the original cleanup.
        store.conn.execute("UPDATE file_rows SET doc_date_checked_year=2025 WHERE id=?", (fid,))
        store.commit()
        with patch.object(store, "replace_chunks", wraps=store.replace_chunks) as cleanup:
            assert store.record_name_only(path, 30, 3, "", "other") == fid
            cleanup.assert_called_once()
        assert store.conn.execute(
            "SELECT doc_date_checked_year FROM file_rows WHERE id=?", (fid,)
        ).fetchone()[0] == 0


def test_fast_metadata_update_rollback_restores_row_and_revision(tmp_path):
    with Store(tmp_path / "index.db") as store:
        path = str(tmp_path / "asset.mp4")
        fid = store.record_name_only(path, 10, 1, "", "other", expect_new=True)
        store.commit()
        prior = revision(store)
        with pytest.raises(RuntimeError, match="abort"):
            with store.file_savepoint():
                assert store.record_name_only(path, 20, 2, "", "other") == fid
                assert revision(store) != prior
                raise RuntimeError("abort")
        store.rollback()
        assert store.get_file(path)["size"] == 10
        assert revision(store) == prior


def test_missing_path_and_old_sqlite_still_use_existing_insert_update(tmp_path):
    with Store(tmp_path / "index.db") as store:
        path = str(tmp_path / "new.mp4")
        fid = store.record_name_only(path, 10, 1, "", "other")
        store.commit()
        with patch("core.store.sqlite3.sqlite_version_info", (3, 34, 0)):
            with patch.object(store, "_refresh_empty_name_only", side_effect=AssertionError("unsupported RETURNING")):
                assert store.record_name_only(path, 20, 2, "", "other") == fid
        assert store.get_file(path)["size"] == 20


@pytest.mark.parametrize("batched", ["0", "1"])
def test_name_only_refresh_cannot_regress_content_revision(tmp_path, monkeypatch, batched):
    monkeypatch.setenv("AUTOFIND_BATCH_CONTENT_REVISION", batched)
    monkeypatch.setattr("core.store.time.time_ns", lambda: 123456)
    with Store(tmp_path / "index.db") as writer:
        name_path = str(tmp_path / "asset.mp4")
        writer.record_name_only(name_path, 10, 1, "", "other", expect_new=True)
        fid = writer.upsert_file(str(tmp_path / "doc.txt"), 12, 1, b"text", "text")
        writer.replace_chunks(fid, "original")
        writer.commit()
        before = writer._chunks_fingerprint()
        writer.replace_chunks(fid, "changed")
        # Flush even in deferred mode to exercise the fast name-only update
        # after a content revision is already reserved in this transaction.
        changed = writer._chunks_fingerprint()
        writer.record_name_only(name_path, 20, 2, "", "other")
        writer.commit()
        with Store(writer.path, readonly=True) as reader:
            assert reader.file_text(fid) == "changed"
            after = reader._chunks_fingerprint()
        assert before[:3] == changed[:3] == after[:3]
        assert before[3] < changed[3] < after[3]
