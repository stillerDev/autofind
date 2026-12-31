import sqlite3

import numpy as np
import pytest

from core import store as storage
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_persist import store_prepared
from core.index_stats import IndexStats
from core.indexer import _store_one
from core.scanner import FileEntry
from core.store import Store


def fail_chunk(store, fid, action="ABORT"):
    store.conn.execute(
        f"CREATE TRIGGER reject_chunks BEFORE INSERT ON chunks WHEN NEW.file_id={int(fid)} BEGIN SELECT RAISE({action}, 'synthetic write failure'); END"
    )
    store.commit()


def test_failed_worker_write_restores_old_metadata_and_pending_fts(tmp_path):
    e = HashingEmbedder()
    s = Store(tmp_path / "index.db", e.name, e.dim)
    try:
        path = str(tmp_path / "a.txt")
        fid = s.upsert_file(path, 10, 1, "old", "text")
        s.replace_chunks(fid, "oldtokendata", vectors=np.ones(e.dim, dtype=np.float32))
        s.commit()
        old_vector = s.conn.execute(
            "SELECT bits FROM file_vectors WHERE file_id=?", (fid,)
        ).fetchone()[0]
        fail_chunk(s, fid)
        stats = IndexStats()
        # Prior fresh file has buffered postings, not yet flushed. The failed
        # update flushes them, then rolls that flush back with the savepoint.
        first = FileEntry(str(tmp_path / "good.txt"), 20, 1, "text")
        s.mark_new(first.path)
        store_prepared(
            first, {"digest": "good", "text": "priorgoodtoken", "spans": [(0, 14)]}, s, stats, False
        )
        assert len(s._pending_fts_rows) == 1
        entry = FileEntry(path, 20, 2, "text")
        with pytest.raises(sqlite3.IntegrityError, match="synthetic write failure"):
            store_prepared(
                entry,
                {"digest": "new", "text": "new bad token", "spans": [(0, 13)]},
                s,
                stats,
                False,
            )
        s.commit()
        assert s.get_file(path)["sha256"] == "old" and s.get_file(path)["mtime"] == 1
        assert s.file_text(fid) == "oldtokendata"
        assert (
            s.conn.execute("SELECT bits FROM file_vectors WHERE file_id=?", (fid,)).fetchone()[0]
            == old_vector
        )
        assert s.bm25("oldtokendata", 10)
        assert s.bm25("priorgoodtoken", 10)
        assert not s.bm25("new", 10)
        assert stats.indexed == 1 and stats.chunks == 1
    finally:
        s.close()


def test_sequential_persistence_error_preserves_old_file_for_retry(tmp_path):
    e = HashingEmbedder()
    s = Store(tmp_path / "index.db", e.name, e.dim)
    try:
        p = tmp_path / "a.txt"
        p.write_text("new content distinct token")
        fid = s.upsert_file(str(p), 10, 1, "old", "text")
        s.replace_chunks(fid, "original text")
        s.commit()
        fail_chunk(s, fid)
        stats = IndexStats()
        entry = FileEntry(str(p), p.stat().st_size, p.stat().st_mtime, "text")
        _store_one(1, entry, IndexConfig(home=tmp_path / "home"), s, e, None, stats, None, 1, 0, 1)
        assert stats.failed == 1 and stats.indexed == 0
        assert s.get_file(str(p))["sha256"] == "old"
        assert s.file_text(fid) == "original text"
        assert s.bm25("original", 10)
    finally:
        s.close()


def test_sqlite_transaction_loss_is_not_swallowed(tmp_path):
    e = HashingEmbedder()
    s = Store(tmp_path / "index.db", e.name, e.dim)
    try:
        path = str(tmp_path / "a.txt")
        fid = s.upsert_file(path, 10, 1, "old", "text")
        s.replace_chunks(fid, "original")
        s.commit()
        fail_chunk(s, fid, "ROLLBACK")
        with pytest.raises(getattr(storage, "FileWriteTransactionLost", RuntimeError)):
            store_prepared(
                FileEntry(path, 10, 2, "text"),
                {"digest": "new", "text": "different", "spans": [(0, 9)]},
                s,
                IndexStats(),
                False,
            )
        assert not s.conn.in_transaction and not s._pending_fts_rows
        assert s.get_file(path)["sha256"] == "old"
    finally:
        s.close()


def test_store_context_rolls_back_on_exception(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with pytest.raises(RuntimeError, match="synthetic failure"):
        with Store(db, e.name, e.dim) as s:
            s.upsert_file(str(tmp_path / "a.txt"), 1, 1, "new", "text")
            raise RuntimeError("synthetic failure")
    with Store(db, e.name, e.dim, readonly=True) as reader:
        assert reader.get_file(str(tmp_path / "a.txt")) is None
