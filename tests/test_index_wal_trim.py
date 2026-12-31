"""Opt-in WAL trimming must never wait on a pinned reader or alter durability."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_checkpoint import trim_large_index_wal
from core.indexer import IndexCancelled, run_index
from core.store import Store


def insert(store: Store, path: Path, text: str) -> None:
    fid = store.upsert_file(str(path), len(text), 1, path.name, "text")
    store.replace_chunks(fid, text, fresh=True)
    store.commit()


def test_large_wal_trim_is_opt_in_and_preserves_committed_data(tmp_path, monkeypatch):
    path = tmp_path / "index.db"
    monkeypatch.delenv("AUTOFIND_INDEX_TRIM_WAL", raising=False)
    monkeypatch.delenv("AUTOFIND_FAST_INDEX", raising=False)
    with Store(path) as store, patch("core.index_checkpoint.MIN_TRIM_WAL_BYTES", 1):
        store.conn.execute("PRAGMA wal_autocheckpoint=0")
        insert(store, tmp_path / "one.txt", "invoice sample")
        wal = Path(str(path) + "-wal")
        before = wal.stat().st_size
        timeout = store.conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert trim_large_index_wal(store) == 0 and wal.stat().st_size == before
        monkeypatch.setenv("AUTOFIND_INDEX_TRIM_WAL", "1")
        assert trim_large_index_wal(store) == before
        assert wal.stat().st_size == 0
        assert store.conn.execute("PRAGMA busy_timeout").fetchone()[0] == timeout
        assert store.conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert store.conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 0
        assert store.bm25("invoice", 10)
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    with Store(path, readonly=True) as reader:
        assert reader.bm25("invoice", 10)
        assert trim_large_index_wal(reader) == 0


def test_pinned_reader_never_waited_on_or_invalidated(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_INDEX_TRIM_WAL", "1")
    path = tmp_path / "index.db"
    with Store(path) as store, patch("core.index_checkpoint.MIN_TRIM_WAL_BYTES", 1):
        store.conn.execute("PRAGMA wal_autocheckpoint=0")
        insert(store, tmp_path / "old.txt", "oldtoken")
        reader = sqlite3.connect(path)
        try:
            reader.execute("BEGIN")
            assert reader.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
            insert(store, tmp_path / "new.txt", "newtoken")
            wal = Path(str(path) + "-wal")
            before = wal.stat().st_size
            timeout = store.conn.execute("PRAGMA busy_timeout").fetchone()[0]
            start = time.monotonic()
            assert trim_large_index_wal(store) == 0
            assert time.monotonic() - start < 1.0  # not the normal 5-second busy timeout
            assert store.conn.execute("PRAGMA busy_timeout").fetchone()[0] == timeout
            assert wal.stat().st_size == before
            assert reader.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
            assert store.bm25("newtoken", 10)
        finally:
            reader.close()
        assert trim_large_index_wal(store) == before
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_run_index_trims_only_after_complete_changed_run(tmp_path, monkeypatch):
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    root = tmp_path / "corpus"
    root.mkdir()
    for i in range(5):
        (root / f"doc{i}.txt").write_text(f"invoice document {i} " * 100, encoding="utf8")
    with Store(config.db_path, encoder.name, encoder.dim) as store:
        with patch("core.indexer.trim_large_index_wal", wraps=trim_large_index_wal) as trim:
            monkeypatch.setenv("AUTOFIND_INDEX_TRIM_WAL", "1")
            def cancelled_stream(*args, **kwargs):
                insert(store, root / "doc0.txt", "checkpoint")
                store.upsert_file(str(root / "doc1.txt"), 100, 1, "pending", "text")
                raise IndexCancelled("synthetic cancel after checkpoint")
            with patch("core.indexer._run_extraction_stream", side_effect=cancelled_stream), pytest.raises(IndexCancelled):
                run_index([root], config, store, encoder, workers=1, commit_every=1)
            trim.assert_not_called()
            assert store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
            stats = run_index([root], config, store, encoder, workers=1)
            assert stats.failed == 0 and stats.indexed > 0
            trim.assert_called_once_with(store)
            trim.reset_mock()
            stats = run_index([root], config, store, encoder, workers=1)
            assert stats.skipped == 5
            trim.assert_not_called()
