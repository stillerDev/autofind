"""Updating unrelated files need not flush buffered FTS insertions."""
import sqlite3
from unittest.mock import patch

import pytest

from core.store import FTS_PLAIN_SQL, Store


def insert(store, path, text):
    fid = store.upsert_file(str(path), len(text), 1, path.name, "text")
    store.replace_chunks(fid, text, fresh=True)
    return fid


def setup_store(tmp_path, legacy):
    store = Store(tmp_path / "index.db")
    if legacy:
        store.conn.execute("DROP TABLE chunks_fts")
        store.conn.execute(FTS_PLAIN_SQL)
        store._fts_delete = False
        store.commit()
    return store


@pytest.mark.parametrize("legacy", [False, True])
def test_unrelated_updates_batch_until_commit_and_same_file_flushes(tmp_path, legacy):
    with setup_store(tmp_path, legacy) as store:
        f1 = insert(store, tmp_path / "one.txt", "oldone")
        f2 = insert(store, tmp_path / "two.txt", "oldtwo")
        store.commit()
        with patch.object(store, "_flush_pending_fts", wraps=store._flush_pending_fts) as flush:
            store.replace_chunks(f1, "newone")
            store.replace_chunks(f2, "newtwo")
            assert len(store._pending_fts_rows) == 2 and flush.call_count == 0
            # Replacing a file whose own row was buffered is different.
            store.replace_chunks(f1, "latestone")
            assert len(store._pending_fts_rows) == 1 and flush.call_count == 1
            store.commit()
        assert store.bm25("latestone", 10) and store.bm25("newtwo", 10)
        assert not store.bm25("newone", 10) and not store.bm25("oldone", 10) and not store.bm25("oldtwo", 10)
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.parametrize("legacy", [False, True])
def test_pending_intersection_flush_rollback_restores_buffer(tmp_path, legacy):
    with setup_store(tmp_path, legacy) as store:
        fid = insert(store, tmp_path / "one.txt", "oldone")
        store.commit()
        with store.file_savepoint():
            store.replace_chunks(fid, "newtoken")
        pending = list(store._pending_fts_rows)
        with pytest.raises(RuntimeError, match="rollback test"):
            with store.file_savepoint():
                store.replace_chunks(fid, "discardtoken")
                raise RuntimeError("rollback test")
        assert store._pending_fts_rows == pending
        assert store.file_text(fid) == "newtoken"
        # Same-connection read flushes immediately, even before commit.
        assert store.bm25("newtoken", 10)
        assert not store.bm25("discardtoken", 10) and not store.bm25("oldone", 10)
        store.rollback()
        assert store.bm25("oldone", 10) and not store.bm25("newtoken", 10)


@pytest.mark.parametrize("legacy", [False, True])
def test_drop_buffered_row_and_reuse_rowid_does_not_leave_posting(tmp_path, legacy):
    with setup_store(tmp_path, legacy) as store:
        a = insert(store, tmp_path / "one.txt", "first")
        store.commit()
        b = insert(store, tmp_path / "two.txt", "second")
        store.drop_file(a)
        assert len(store._pending_fts_rows) == 1
        store.drop_file(b)  # discard pending maximum chunk row safely
        c = insert(store, tmp_path / "three.txt", "third")
        store.commit()
        assert store.bm25("third", 10)
        assert not store.bm25("second", 10) and not store.bm25("first", 10)
        assert store.file_text(c) == "third"
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.parametrize("legacy", [False, True])
def test_other_connection_sees_atomic_fts_commit(tmp_path, legacy):
    with setup_store(tmp_path, legacy) as store:
        f1 = insert(store, tmp_path / "one.txt", "oldone")
        f2 = insert(store, tmp_path / "two.txt", "oldtwo")
        store.commit()
        reader = sqlite3.connect(store.path)
        try:
            def count(term):
                return reader.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH ?", (term,)).fetchone()[0]

            reader.execute("BEGIN")
            assert count("oldone") == count("oldtwo") == 1
            store.replace_chunks(f1, "newone")
            store.replace_chunks(f2, "newtwo")
            assert len(store._pending_fts_rows) == 2
            assert count("oldone") == count("oldtwo") == 1
            assert count("newone") == count("newtwo") == 0
            store.commit()
            assert count("oldone") == count("oldtwo") == 1
            reader.commit()
            assert count("oldone") == count("oldtwo") == 0
            assert count("newone") == count("newtwo") == 1
        finally:
            reader.close()
