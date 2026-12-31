"""Digest-only refresh preserves existing content and proves the writer row."""
from __future__ import annotations

import hashlib
from unittest.mock import patch

import pytest

from core.index_persist import PreparedReuseInvalid, store_prepared
from core.index_stats import IndexStats
from core.scanner import FileEntry
from core.store import Store


def revision(store):
    return store.conn.execute(
        "SELECT value FROM meta WHERE key='bm25_content_revision'"
    ).fetchone()[0]


def counters(store):
    return tuple(store.conn.execute(
        "SELECT names,content,vectors,aux,personal,history FROM autofind_generation_v1"
    ).fetchone())


@pytest.mark.parametrize("generation", ["off", "v1", "v2"])
def test_digest_refresh_matches_old_metadata_and_revision(tmp_path, monkeypatch, generation):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0" if generation == "off" else "1")
    monkeypatch.setenv("AUTOFIND_GENERATION_BATCH", "1" if generation == "v2" else "0")
    path = str(tmp_path / "doc.txt")
    digest = hashlib.sha256(b"old").digest()
    results = []
    for mode in ("old", "new"):
        with Store(tmp_path / f"{mode}.db") as store:
            fid = store.upsert_file(path, 10, 1, digest, "text")
            store.replace_chunks(fid, "searchable invoice", doc_date="2024-01-03")
            store.set_note(fid, "keep")
            store.set_pin(fid, True)
            store.commit()
            before_revision = revision(store)
            before_gen = store._vec_gen
            before_clock = None if generation == "off" else counters(store)
            if generation != "off":
                assert store._generation_version == (2 if generation == "v2" else 1)
            if mode == "old":
                with store.file_savepoint():
                    store.refresh_indexed_metadata(fid, 20, 2, "text", digest)
            else:
                with patch.object(store, "get_file", side_effect=AssertionError("unnecessary row read")):
                    stats = IndexStats()
                    assert store_prepared(
                        FileEntry(path, 20, 2, "text"), {"status":"same-content", "digest":digest}, store, stats,
                    ) == "same-content"
                    assert stats.skipped == 1 and not stats.failed
            store.commit()
            assert revision(store) == before_revision
            assert store._vec_gen == before_gen
            assert store.notes_for([fid]) == {fid: "keep"}
            assert fid in store.pinned_ids()
            row = store.get_file(path)
            postings = [tuple(r) for r in store.conn.execute(
                "SELECT rowid,bm25(chunks_fts) FROM chunks_fts WHERE chunks_fts MATCH 'invoice'"
            )]
            delta = tuple(b-a for a,b in zip(before_clock, counters(store), strict=True)) if before_clock else None
            results.append((tuple(row[k] for k in ("id","size","mtime","kind","sha256","text_hash","doc_date")),
                            postings,delta))
    assert results[0] == results[1]


def test_atomic_digest_refresh_rejects_missing_stale_force_and_rolls_back(tmp_path):
    path = str(tmp_path / "doc.txt")
    digest = hashlib.sha256(b"old").digest()
    with Store(tmp_path / "index.db") as store:
        fid = store.upsert_file(path, 10, 1, digest, "text")
        store.replace_chunks(fid, "old body")
        store.commit()
        prepared = {"status": "same-content", "digest": digest}
        entry = FileEntry(path, 20, 2, "text")
        with pytest.raises(PreparedReuseInvalid):
            store_prepared(entry, prepared, store, IndexStats(), force=True)
        with pytest.raises(PreparedReuseInvalid):
            store_prepared(entry, {"status": "same-content", "digest": bytes(32)}, store, IndexStats())
        with pytest.raises(PreparedReuseInvalid):
            store_prepared(FileEntry(str(tmp_path/"missing.txt"),20,2,"text"), prepared, store, IndexStats())
        store.rollback()
        assert store.get_file(path)["size"] == 10
        with pytest.raises(RuntimeError, match="abort"):
            with store.file_savepoint():
                assert store.refresh_nonimage_if_digest(path, 20, 2, "text", digest)
                raise RuntimeError("abort")
        store.rollback()
        assert store.get_file(path)["id"] == fid and store.get_file(path)["size"] == 10
        assert store.file_text(fid) == "old body"


def test_legacy_digest_keeps_old_path_and_count_changes_is_supported(tmp_path):
    path = str(tmp_path / "doc.txt")
    with Store(tmp_path / "index.db") as store:
        fid = store.upsert_file(path, 10, 1, b"legacy", "text")
        store.commit()
        with patch.object(store, "refresh_nonimage_if_digest", side_effect=AssertionError("legacy digest")):
            assert store_prepared(
                FileEntry(path, 11, 2, "text"), {"status":"same-content", "digest":b"legacy"}, store, IndexStats(),
            ) == "same-content"
        store.commit()
        assert store.get_file(path)["id"] == fid and store.get_file(path)["size"] == 11
        digest = hashlib.sha256(b"new").digest()
        store.upsert_file(path, 11, 2, digest, "text")
        store.commit()
        store.conn.execute("PRAGMA count_changes=ON")
        assert store.refresh_nonimage_if_digest(path, 12, 3, "text", digest)
        assert not store.refresh_nonimage_if_digest(path, 13, 4, "text", bytes(32))
        store.commit()
        assert store.get_file(path)["size"] == 12


def test_image_digest_refresh_keeps_payload_validation_and_image_stamps(tmp_path):
    path = str(tmp_path / "image.png")
    digest = hashlib.sha256(b"image").digest()
    with Store(tmp_path / "index.db") as store:
        fid = store.upsert_file(path, 10, 1, digest, "image")
        store.upsert_image(path, fid, digest, 1, 1, 10, 1, b"thumb", "ocr", "test", None)
        store.commit()
        payload = {"status": "same-content", "digest": digest}
        with patch.object(store, "refresh_nonimage_if_digest", side_effect=AssertionError("image path")):
            assert store_prepared(FileEntry(path, 10, 2, "image"), payload, store, IndexStats()) == "same-content"
            store.commit()
            image = store.image_by_file_id(fid)
            assert image["mtime"] == 2 and image["thumb"] == b"thumb" and image["ocr_text"] == "ocr"
            store.conn.execute("DELETE FROM images WHERE file_id=?", (fid,))
            store.commit()
            with pytest.raises(PreparedReuseInvalid):
                store_prepared(FileEntry(path, 10, 3, "image"), payload, store, IndexStats())
        store.rollback()
        assert store.get_file(path)["mtime"] == 2
