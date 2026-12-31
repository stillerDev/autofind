"""Large FTS batches produce text lazily without changing transactional semantics."""
from __future__ import annotations

import sqlite3
from unittest.mock import patch

import pytest

from core.store import FTS_PLAIN_SQL, Store, cjk_bigrams


def count(conn, term):
    return conn.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH ?", (term,)).fetchone()[0]


def insert(store, path, text):
    fid = store.upsert_file(str(path), 100, 1, path.name, "text")
    store.replace_chunks(fid, text, fresh=True)
    return fid


def fail_second(text):
    if "secondtoken" in text:
        raise RuntimeError("forced transform failure")
    return cjk_bigrams(text)


@pytest.mark.parametrize("legacy", [False, True])
def test_failed_lazy_flush_retains_descriptors_for_exact_retry(tmp_path, legacy):
    with Store(tmp_path / "index.db") as store, patch("core.store.FTS_WRITE_BATCH_ROWS", 2):
        if legacy:
            store.conn.execute("DROP TABLE chunks_fts")
            store.conn.execute(FTS_PLAIN_SQL)
            store._fts_delete = False
            store.commit()
        insert(store, tmp_path / "prior.txt", "priorword")
        with patch("core.store.cjk_bigrams", side_effect=fail_second), pytest.raises(RuntimeError):
            insert(store, tmp_path / "large.txt", ["firsttoken 中文", "secondtoken", "lasttoken"])
        assert len(store._pending_fts_rows) == 4
        assert isinstance(store._pending_fts_rows[0][1], str)
        assert all(isinstance(item[1], tuple) for item in store._pending_fts_rows[1:])
        assert count(store.conn, "priorword") == count(store.conn, "firsttoken") == 0
        store.commit()  # the complete original batch is replayed, no lost rows
        for token in ("priorword", "firsttoken", "secondtoken", "lasttoken", "中文"):
            assert count(store.conn, token) == 1
        assert not store._pending_fts_rows
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.parametrize("legacy", [False, True])
def test_lazy_file_savepoint_rolls_back_without_publishing_prior_rows(tmp_path, legacy):
    with Store(tmp_path / "index.db") as store, patch("core.store.FTS_WRITE_BATCH_ROWS", 2):
        if legacy:
            store.conn.execute("DROP TABLE chunks_fts")
            store.conn.execute(FTS_PLAIN_SQL)
            store._fts_delete = False
            store.commit()
        insert(store, tmp_path / "prior.txt", "priorword")
        previous = list(store._pending_fts_rows)
        # Failure after a successful lazy flush must restore pre-file buffer,
        # because SQLite rolled back those earlier postings along with new ones.
        with pytest.raises(RuntimeError):
            with store.file_savepoint():
                insert(store, tmp_path / "failed.txt", ["firsttoken", "secondtoken", "lasttoken"])
                assert not store._pending_fts_rows
                raise RuntimeError("fail after flush")
        assert store._pending_fts_rows == previous
        assert count(store.conn, "priorword") == count(store.conn, "firsttoken") == 0
        assert store.get_file(str(tmp_path / "failed.txt")) is None
        with store.file_savepoint():
            insert(store, tmp_path / "success.txt", ["alpha", "beta", "gamma"])
        reader = sqlite3.connect(store.path)
        try:
            assert count(reader, "priorword") == count(reader, "alpha") == 0
            store.commit()
            assert count(reader, "priorword") == count(reader, "alpha") == 1
            assert count(reader, "firsttoken") == 0
        finally:
            reader.close()


def test_repeated_lazy_cjk_transform_reuse_is_local_and_exact(tmp_path):
    with Store(tmp_path / "index.db") as store, patch("core.store.FTS_WRITE_BATCH_ROWS", 2):
        rows = ["中文 firsttoken", "中文 secondtoken"] * 10
        with patch("core.store.cjk_bigrams", wraps=cjk_bigrams) as transform:
            insert(store, tmp_path / "repeat.txt", rows)
            assert transform.call_count == 2
            insert(store, tmp_path / "repeat2.txt", rows)
            assert transform.call_count == 4  # no cache survives a flush
        store.commit()
        assert count(store.conn, "中文") == 40
        assert count(store.conn, "firsttoken") == count(store.conn, "secondtoken") == 20


def test_lazy_cjk_cache_bound_and_unique_probe_limit(tmp_path):
    with Store(tmp_path / "index.db") as store, patch("core.store.FTS_WRITE_BATCH_ROWS", 2):
        unique = [f"中文 key{i:03}" for i in range(260)]
        limited = [*unique[:130], unique[0], unique[127], unique[128], unique[129]]
        with patch("core.store.cjk_bigrams", wraps=cjk_bigrams) as transform:
            insert(store, tmp_path / "capacity.txt", limited)
            assert transform.call_count == 132  # two of the late rows exceed the 128-entry cap
        probe = [*unique, *unique[:10]]
        with patch("core.store.cjk_bigrams", wraps=cjk_bigrams) as transform:
            insert(store, tmp_path / "unique.txt", probe)
            assert transform.call_count == len(probe)  # stopped after 256 misses, same row output
        store.commit()
        assert count(store.conn, "中文") == len(limited) + len(probe)
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
