"""A process-worker reader has no pinned snapshot or cross-thread reuse."""
import multiprocessing
import sqlite3
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from unittest.mock import patch

import pytest

from core import index_image_dedupe as twin
from core.config import IndexConfig
from core.index_workers import worker_init


def make_db(path):
    writer = sqlite3.connect(path)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.executescript("CREATE TABLE images(id INTEGER PRIMARY KEY,path TEXT NOT NULL,sha256 BLOB,phash INTEGER); CREATE INDEX idx_images_sha ON images(sha256); CREATE INDEX idx_images_phash ON images(phash);")
    writer.execute("INSERT INTO images VALUES(?,?,?,?)", (1, "original", b"old", 7))
    writer.commit()
    return writer


def test_reused_reader_sees_latest_commits_without_pin(tmp_path):
    path = tmp_path / "index.db"
    writer = make_db(path)
    reader = twin._WorkerTwinReader(path)
    try:
        with patch.object(twin, "_WORKER_READER", reader):
            assert twin.find_twin_image(path, b"new", 7) == "original"
            conn = reader.conn
            assert conn is not None and not conn.in_transaction
            assert conn.execute("PRAGMA cache_size").fetchone()[0] == -128
            writer.execute("INSERT INTO images VALUES(?,?,?,?)", (2, "exact", b"new", 8))
            writer.commit()
            assert twin.find_twin_image(path, b"new", 7) == "exact"
            assert conn is reader.conn and not conn.in_transaction
            writer.execute("DELETE FROM images WHERE id=2")
            writer.commit()
            assert twin.find_twin_image(path, b"new", 7) == "original"
            assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                conn.execute("DELETE FROM images")
    finally:
        reader.close()
        writer.close()
    path.unlink()


def test_unknown_or_changed_file_identity_retires_reader(tmp_path):
    path = tmp_path / "index.db"
    writer = make_db(path)
    reader = twin._WorkerTwinReader(path)
    try:
        with patch.object(twin, "_WORKER_READER", reader):
            assert twin.find_twin_image(path, b"old", 7) == "original"
            old = reader.conn
            with patch.object(reader, "_identity", return_value=None):
                assert twin.find_twin_image(path, b"old", 7) == "original"  # one-off fallback
            assert reader.conn is None
            with pytest.raises(sqlite3.ProgrammingError):
                old.execute("SELECT 1")
            assert twin.find_twin_image(path, b"old", 7) == "original"
            identity = reader.identity
            changed = (identity[0], identity[1] + 1)
            with patch.object(reader, "_identity", side_effect=[identity, changed]):
                assert twin.find_twin_image(path, b"old", 7) is None  # detached snapshot rejected
            assert reader.conn is None
    finally:
        reader.close()
        writer.close()


def test_other_thread_uses_own_short_lived_reader(tmp_path):
    path = tmp_path / "index.db"
    writer = make_db(path)
    reader = twin._WorkerTwinReader(path)
    try:
        with patch.object(twin, "_WORKER_READER", reader):
            assert twin.find_twin_image(path, b"old", 7) == "original"
            own = reader.conn
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(twin.find_twin_image, path, b"old", 7).result() == "original"
            assert reader.conn is own and not own.in_transaction
    finally:
        reader.close()
        writer.close()


def test_process_pool_shutdown_releases_windows_database_handle(tmp_path):
    config = IndexConfig(home=tmp_path, ocr_enabled=False)
    writer = make_db(config.db_path)
    writer.close()
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"),
                             initializer=worker_init, initargs=(config, False, "hashing", True)) as pool:
        assert pool.submit(twin.find_twin_image, config.db_path, b"old", 7).result(timeout=30) == "original"
        assert pool.submit(twin.find_twin_image, config.db_path, b"old", 7).result(timeout=30) == "original"
    # Windows refuses removal if a worker retained an open DB handle.
    config.db_path.unlink()
