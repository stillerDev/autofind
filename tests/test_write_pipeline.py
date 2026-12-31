from __future__ import annotations

import os
import sqlite3
import threading
import time
from concurrent.futures import Future
from contextlib import closing
from unittest.mock import patch

import pytest

from core import indexer
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_extract import _extract_text_job
from core.index_persist import PreparedReuseInvalid, store_prepared
from core.index_stats import IndexStats
from core.scanner import FileEntry
from core.store import Store


def snapshot(path):
    stamp = path.stat()
    return FileEntry(str(path), stamp.st_size, stamp.st_mtime, "text")


def write(path, text):
    path.write_text(text * 12, encoding="utf-8")
    return snapshot(path)


def test_same_content_touch_skips_embed_and_forced_reindex_does_not(tmp_path):
    e = HashingEmbedder()
    c = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    root = tmp_path / "corpus"
    root.mkdir()
    path = root / "doc.txt"
    write(path, "example invoice document ")
    with Store(c.db_path, e.name, e.dim) as store:
        indexer.run_index([root], c, store, e, workers=1)
        old_id = store.get_file(str(path))["id"]
        store.set_note(old_id, "preserve notes")
        store.set_pin(old_id, True)
        store.commit()
        old = path.stat()
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns + 2_000_000_000))
        with patch.object(e, "encode_passages", side_effect=AssertionError("unnecessary embedding")):
            stats = indexer.run_index([root], c, store, e, workers=1)
        assert stats.indexed == 0 and stats.skipped == 1 and stats.failed == 0
        assert store.get_file(str(path))["mtime"] == path.stat().st_mtime
        with patch.object(e, "encode_passages", wraps=e.encode_passages) as embed:
            assert indexer.index_single(store, e, path, c) > 0
            assert embed.call_count == 1
        assert store.get_file(str(path))["id"] == old_id
        assert store.notes_for([old_id]) == {old_id: "preserve notes"}
        assert old_id in store.pinned_ids()


def test_stale_digest_only_prepared_result_cannot_overwrite_other_writer(tmp_path):
    e = HashingEmbedder()
    c = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    root = tmp_path / "corpus"
    root.mkdir()
    path = root / "doc.txt"
    entry = write(path, "original content ")
    with Store(c.db_path, e.name, e.dim) as writer:
        indexer.run_index([root], c, writer, e, workers=1)
        entry.indexed_digest = writer.get_file(entry.path)["sha256"]
        result = _extract_text_job(entry, c, embedder=e)
        assert result["status"] == "same-content"
        fid = writer.get_file(entry.path)["id"]
        with Store(c.db_path, e.name, e.dim) as other:
            other.upsert_file(entry.path, entry.size, entry.mtime, b"other digest", "text")
            other.replace_chunks(fid, "other writer preserved")
            other.commit()
        with pytest.raises(PreparedReuseInvalid):
            store_prepared(entry, result, writer, IndexStats())
        writer.commit()
        assert writer.file_text(fid) == "other writer preserved"
        assert writer.get_file(entry.path)["sha256"] == b"other digest"


def test_another_writer_inserting_after_scan_does_not_leave_duplicate_chunks(tmp_path):
    e = HashingEmbedder()
    c = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    path = tmp_path / "doc.txt"
    entry = write(path, "actual document unique text ")
    prepared = _extract_text_job(entry, c, embedder=e)
    with Store(c.db_path, e.name, e.dim) as writer:
        writer.mark_new(entry.path)
        with Store(c.db_path, e.name, e.dim) as other:
            fid = other.upsert_file(entry.path, 10, 1, b"old digest", "text")
            other.replace_chunks(fid, "old content from other writer")
            other.set_note(fid, "other writer note")
            other.set_pin(fid, True)
            other.commit()
        stats = IndexStats()
        assert store_prepared(entry, prepared, writer, stats, False) == "index"
        writer.commit()
        assert writer.get_file(entry.path)["id"] == fid
        assert writer.notes_for([fid]) == {fid: "other writer note"}
        assert fid in writer.pinned_ids()
        assert writer.file_text(fid) == prepared["text"]
        assert writer.conn.execute("SELECT COUNT(*) FROM chunks WHERE file_id=?", (fid,)).fetchone()[0] == len(prepared["spans"])
        assert not writer.bm25("old content from other writer", 10)
        assert not writer._new_paths


def test_scheduler_retries_stale_fast_result_with_full_preparation(tmp_path):
    e = HashingEmbedder()
    c = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    root = tmp_path / "corpus"
    root.mkdir()
    path = root / "doc.txt"
    entry = write(path, "actual synthetic searchable content ")
    with Store(c.db_path, e.name, e.dim) as writer:
        indexer.run_index([root], c, writer, e, workers=1)
        fid = writer.get_file(entry.path)["id"]
        stamp = path.stat()
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
        class Pool:
            def submit(self, op, arg, cfg):
                result = op(arg, cfg)
                assert result[0]["status"] == "same-content"
                with Store(c.db_path, e.name, e.dim) as other:
                    other.upsert_file(entry.path, 7, 3, b"wrong digest", "text")
                    other.replace_chunks(fid, "raced replacement body")
                    other.commit()
                f = Future()
                f.set_result(result)
                return f

            def shutdown(self, cancel_futures=False):
                assert cancel_futures
        with patch("core.index_extract._worker_embedder", return_value=e), patch.object(indexer, "_open_pool", return_value=Pool()):
            stats = indexer.run_index([root], c, writer, e, workers=2)
        assert stats.failed == 0 and stats.indexed == 1
        assert "actual synthetic searchable content" in writer.file_text(fid)
        assert writer.get_file(entry.path)["sha256"] != b"wrong digest"


def test_interactive_prepare_does_not_hold_writer_lock(tmp_path):
    c = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    root = tmp_path / "corpus"
    root.mkdir()
    write(root / "doc.txt", "slow preparation synthetic document ")
    entered, leave = threading.Event(), threading.Event()

    class SlowEmbedder(HashingEmbedder):
        def encode_passages(self, chunks):
            entered.set()
            assert leave.wait(5)
            return super().encode_passages(chunks)
    e = SlowEmbedder()
    with Store(c.db_path, e.name, e.dim):
        pass
    errors = []

    def worker():
        try:
            with Store(c.db_path, e.name, e.dim) as store:
                indexer.run_index([root], c, store, e, workers=1, interactive=True)
        except Exception as exc:
            errors.append(exc)
            entered.set()

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert entered.wait(5) and not errors
        with closing(sqlite3.connect(c.db_path, timeout=0.25)) as other:
            start = time.perf_counter()
            other.execute("INSERT INTO recent_searches(q,at) VALUES('synthetic lock probe',1)")
            other.commit()
            assert time.perf_counter() - start < 0.25
    finally:
        leave.set()
        thread.join(10)
    assert not thread.is_alive() and not errors
