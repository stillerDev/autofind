"""Opt-in index transient memory must not change durability or TEMP objects."""
import os
import subprocess
import sys
from unittest.mock import patch

import pytest

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_checkpoint import indexing_temp_store_policy
from core.indexer import IndexCancelled, run_index
from core.store import Store


def pragma(store, name):
    return int(store.conn.execute("PRAGMA " + name).fetchone()[0])


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOFIND_INDEX_TEMP_MEMORY", raising=False)
    monkeypatch.delenv("AUTOFIND_FAST_INDEX", raising=False)
    e = HashingEmbedder()
    s = Store(tmp_path / "index.db", e.name, e.dim)
    yield s
    s.close()


def test_opt_in_restores_setting_and_preserves_wal_durability(store, monkeypatch):
    original = pragma(store, "temp_store")
    checkpoint = pragma(store, "wal_autocheckpoint")
    with indexing_temp_store_policy(store) as chosen:
        assert chosen is None
    monkeypatch.setenv("AUTOFIND_INDEX_TEMP_MEMORY", "1")
    with patch("core.index_checkpoint._available_memory_bytes", return_value=2**31):
        with pytest.raises(RuntimeError, match="test exception"):
            with indexing_temp_store_policy(store) as chosen:
                assert chosen == 2 and pragma(store, "temp_store") == 2
                assert pragma(store, "synchronous") == 1
                assert pragma(store, "wal_autocheckpoint") == checkpoint
                assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
                raise RuntimeError("test exception")
        assert pragma(store, "temp_store") == original
        with indexing_temp_store_policy(store) as chosen:
            assert chosen == 2
        assert pragma(store, "temp_store") == original


def test_low_or_unknown_ram_readonly_and_existing_memory_config_are_skipped(store, monkeypatch):
    monkeypatch.setenv("AUTOFIND_INDEX_TEMP_MEMORY", "1")
    original = pragma(store, "temp_store")
    for available in (None, 2**20):
        with patch("core.index_checkpoint._available_memory_bytes", return_value=available):
            with indexing_temp_store_policy(store) as chosen:
                assert chosen is None and pragma(store, "temp_store") == original
    with patch("core.index_checkpoint._available_memory_bytes", return_value=2**31):
        with Store(store.path, readonly=True) as reader:
            with indexing_temp_store_policy(reader) as chosen:
                assert chosen is None
        store.conn.execute("PRAGMA temp_store=MEMORY")
        with indexing_temp_store_policy(store) as chosen:
            assert chosen is None and pragma(store, "temp_store") == 2


def test_temp_objects_and_active_transaction_are_not_reset(store, monkeypatch):
    monkeypatch.setenv("AUTOFIND_INDEX_TEMP_MEMORY", "1")
    original = pragma(store, "temp_store")
    with patch("core.index_checkpoint._available_memory_bytes", return_value=2**31):
        store.conn.execute("CREATE TEMP TABLE caller_temp(value TEXT)")
        store.conn.execute("INSERT INTO caller_temp VALUES('keep')")
        store.commit()
        with indexing_temp_store_policy(store) as chosen:
            assert chosen is None and pragma(store, "temp_store") == original
        assert store.conn.execute("SELECT value FROM caller_temp").fetchone()[0] == "keep"
        store.conn.execute("DROP TABLE caller_temp")
        store.commit()
        store.conn.execute("BEGIN IMMEDIATE")
        with indexing_temp_store_policy(store) as chosen:
            assert chosen is None and store.conn.in_transaction
        store.rollback()
        # A caller callback may create TEMP data after opting in. Do not lose
        # that data simply to restore the previous preference.
        with indexing_temp_store_policy(store) as chosen:
            assert chosen == 2
            store.conn.execute("CREATE TEMP TABLE created_during_run(value TEXT)")
            store.conn.execute("INSERT INTO created_during_run VALUES('also keep')")
            store.commit()
        assert pragma(store, "temp_store") == 2
        assert store.conn.execute("SELECT value FROM created_during_run").fetchone()[0] == "also keep"


def test_run_index_cancellation_restores_setting_and_keeps_only_committed_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_INDEX_TEMP_MEMORY", "1")
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    e = HashingEmbedder()
    root = tmp_path / "tree"
    root.mkdir()
    with Store(config.db_path, e.name, e.dim) as store:
        original = pragma(store, "temp_store")
        first = str(root / "checkpoint.txt")
        second = str(root / "pending.txt")

        def cancelled_stream(*args, **kwargs):
            assert pragma(store, "temp_store") == 2 and pragma(store, "synchronous") == 1
            with store.file_savepoint():
                file_id = store.upsert_file(first, 9, 1, b"one", "text")
                store.replace_chunks(file_id, "checkpointtoken")
            store.commit()
            with store.file_savepoint():
                file_id = store.upsert_file(second, 9, 1, b"two", "text")
                store.replace_chunks(file_id, "pendingtoken")
            raise IndexCancelled("synthetic cancel")

        with patch("core.index_checkpoint._available_memory_bytes", return_value=2**31), patch("core.indexer._run_extraction_stream", side_effect=cancelled_stream):
            with pytest.raises(IndexCancelled, match="synthetic cancel"):
                run_index([root], config, store, e, workers=1)
        assert pragma(store, "temp_store") == original
        assert not store.conn.in_transaction
        assert store.get_file(first) is not None and store.get_file(second) is None
        assert store.bm25("checkpointtoken", 10) and not store.bm25("pendingtoken", 10)


def test_abrupt_writer_exit_keeps_committed_wal_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_INDEX_TEMP_MEMORY", "1")
    script = r"""
import os, sys
from pathlib import Path
from unittest.mock import patch
from core.index_checkpoint import indexing_temp_store_policy
from core.store import Store
home = Path(sys.argv[1])
store = Store(home / "index.db")
with patch("core.index_checkpoint._available_memory_bytes", return_value=2**31):
    with indexing_temp_store_policy(store) as chosen:
        assert chosen == 2
        assert store.conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        fid = store.upsert_file(str(home / "committed.txt"), 10, 1, b"one", "text")
        store.replace_chunks(fid, "durabletoken")
        store.commit()
        with store.file_savepoint():
            fid = store.upsert_file(str(home / "pending.txt"), 10, 1, b"two", "text")
            store.replace_chunks(fid, "discardtoken")
        os._exit(7)
"""
    env = dict(os.environ, AUTOFIND_HOME=str(tmp_path), PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path)], env=env, capture_output=True, timeout=30)
    assert result.returncode == 7, result.stderr
    with Store(tmp_path / "index.db") as store:
        assert store.get_file(str(tmp_path / "committed.txt")) is not None
        assert store.get_file(str(tmp_path / "pending.txt")) is None
        assert store.bm25("durabletoken", 10) and not store.bm25("discardtoken", 10)
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
