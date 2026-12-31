"""Opt-in transaction-batched domain clock: fail-closed guard and exact old writers."""
from __future__ import annotations

import sqlite3
import subprocess
import sys
import threading
from contextlib import closing

import pytest

from core import nameindex, store_generation, vault
from core.embed import HashingEmbedder
from core.search import scoped_file_ids
from core.store import Store


def _enabled(monkeypatch, batch=True):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
    monkeypatch.setenv("AUTOFIND_GENERATION_BATCH", "1" if batch else "0")


def _active(conn):
    return conn.execute("SELECT active FROM autofind_generation_v1 WHERE id=1").fetchone()[0]


def test_v1_readonly_never_migrates_upgrade_is_exact(monkeypatch, tmp_path):
    _enabled(monkeypatch, False)
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer:
        writer.upsert_file(str(tmp_path / "old.txt"), 1, 1, "old", "text")
        writer.commit()
        original = writer.generation_token("result")
        assert writer._generation_version == 1 and original is not None
    _enabled(monkeypatch, True)
    with Store(db, e.name, e.dim, readonly=True) as reader:
        assert reader.generation_token("result") == original
        assert store_generation._table_sql(reader.conn) == store_generation.TABLE_SQL
    with Store(db, e.name, e.dim) as writer:
        assert writer._generation_version == 2
        assert store_generation._table_sql(writer.conn) == store_generation.TABLE_SQL_V2
        assert store_generation._trigger_rows(writer.conn) == store_generation.TRIGGERS_V2
        assert writer.generation_token("result")[3] != original[3]
        assert _active(writer.conn) == 0
        assert writer.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
    _enabled(monkeypatch, False)
    with Store(db, e.name, e.dim) as writer:
        assert writer._generation_version == 2  # no downgrade
        assert writer.generation_token("result") is not None


def test_batch_exact_reader_lock_external_writer_and_history(monkeypatch, tmp_path):
    _enabled(monkeypatch)
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer, Store(db, e.name, e.dim, readonly=True) as reader:
        before = reader.generation_token("result")
        assert before is not None
        for i in range(10):
            with writer.file_savepoint():
                fid = writer.upsert_file(str(tmp_path / f"{i}.txt"), 10, 1, str(i), "text")
                writer.replace_chunks(fid, ["invoice", "project"], None)
        assert _active(writer.conn) == 1 and _active(reader.conn) == 0
        assert reader.generation_token("result") == before
        assert writer.generation_token("result") is None
        locked = []

        def competing_writer():
            with closing(sqlite3.connect(db, timeout=0.1)) as external:
                try:
                    external.execute("INSERT INTO recent_searches VALUES ('while locked',1)")
                    external.commit()
                except sqlite3.OperationalError:
                    locked.append(True)

        th = threading.Thread(target=competing_writer)
        th.start()
        th.join(timeout=3)
        assert locked == [True]
        writer.commit()
        assert _active(writer.conn) == _active(reader.conn) == 0
        after = reader.generation_token("result")
        assert after[-5:] == (*[v + 1 for v in before[-5:-1]], before[-1])
        assert reader.conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 20
        assert reader.conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == 20
        with closing(sqlite3.connect(db)) as external:
            h_before = reader.generation_token("history")
            external.execute("INSERT INTO recent_searches VALUES ('history',1)")
            external.commit()
            assert reader.generation_token("history") != h_before
            assert reader.generation_token("result") == after
            ext_before = reader.generation_token("names")
            content_before = reader.generation_token("content")
            external.execute("UPDATE file_rows SET name='new.txt' WHERE id=?", (fid,))
            external.commit()
            assert reader.generation_token("names") != ext_before
            assert reader.generation_token("content") == content_before


def test_savepoint_error_and_outer_rollback_do_not_persist_guard(monkeypatch, tmp_path):
    _enabled(monkeypatch)
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer, Store(db, e.name, e.dim, readonly=True) as reader:
        before = reader.generation_token("result")
        with writer.file_savepoint():
            good = writer.upsert_file(str(tmp_path / "good.txt"), 10, 1, "good", "text")
            writer.replace_chunks(good, ["good"], None)
        with pytest.raises(RuntimeError):
            with writer.file_savepoint():
                bad = writer.upsert_file(str(tmp_path / "bad.txt"), 10, 1, "bad", "text")
                writer.replace_chunks(bad, ["bad"], None)
                raise RuntimeError("failed file")
        assert len(writer._pending_fts_rows) == 1
        writer.commit()
        after = reader.generation_token("result")
        assert after != before and _active(reader.conn) == 0
        assert reader.conn.execute("SELECT name FROM files").fetchone()[0] == "good.txt"
        assert reader.conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == 1
        with writer.file_savepoint():
            bad = writer.upsert_file(str(tmp_path / "rollback.txt"), 10, 1, "rollback", "text")
            writer.replace_chunks(bad, ["rollback"], None)
        writer.rollback()
        assert reader.generation_token("result") == after
        assert _active(reader.conn) == 0
        assert reader.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1


def test_abnormal_raw_commit_refuses_token_and_recovers_epoch(monkeypatch, tmp_path):
    _enabled(monkeypatch)
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    writer = Store(db, e.name, e.dim)
    try:
        before = writer.generation_token("result")
        writer.upsert_file(str(tmp_path / "raw.txt"), 1, 1, "raw", "other")
        writer.conn.commit()  # deliberately bypass the controlled Store protocol
        assert _active(writer.conn) == 1 and writer.generation_token("result") is None
    finally:
        writer.close()  # do not invoke Store.__exit__, which safely finishes guard
    with Store(db, e.name, e.dim, readonly=True) as reader, closing(sqlite3.connect(db)) as external:
        assert reader.generation_token("result") is None
        assert store_generation.tracking_present(reader.conn)
        external.execute("UPDATE file_rows SET name='external.txt'")
        external.commit()
        assert reader.generation_token("result") is None
        assert scoped_file_ids(reader, [str(tmp_path / "external.txt")])
    nameindex.NAME_CACHE.clear()
    with Store(db, e.name, e.dim) as writer:
        recovered = writer.generation_token("result")
        assert recovered is not None and recovered[3] != before[3] and _active(writer.conn) == 0
        assert writer.conn.execute("SELECT name FROM files").fetchone()[0] == "external.txt"


def test_crashed_batch_rolls_back_guard_generation_and_rows(monkeypatch, tmp_path):
    _enabled(monkeypatch)
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer:
        before = writer.generation_token("result")
    script = ("import os,sys; from pathlib import Path; from core.store import Store; from core.embed import HashingEmbedder; "
              "e=HashingEmbedder(); s=Store(Path(sys.argv[1]),e.name,e.dim); "
              "s.upsert_file('C:/synthetic/not_committed.txt',1,1,'data','text'); "
              "assert s.conn.execute('SELECT active FROM autofind_generation_v1').fetchone()[0]==1; os._exit(23)")
    proc = subprocess.run([sys.executable, "-c", script, str(db)], cwd=str(__import__('pathlib').Path(__file__).parent.parent), timeout=15)
    assert proc.returncode == 23
    with Store(db, e.name, e.dim, readonly=True) as reader:
        assert reader.generation_token("result") == before and _active(reader.conn) == 0
        assert reader.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 0
        assert reader.conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def test_controlled_seal_unseal_clears_guard(monkeypatch, tmp_path):
    _enabled(monkeypatch)
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    try:
        vault.install(None)
        with Store(db, e.name, e.dim) as writer:
            fid = writer.upsert_file(str(tmp_path / "doc.txt"), 1, 1, "digest", "text")
            writer.replace_chunks(fid, ["invoice"], None)
            writer.commit()
            before = writer.generation_token("result")
            # Start a metadata-only write before controlled seal's internal commits.
            writer.upsert_file(str(tmp_path / "metadata.txt"), 1, 1, "meta", "other")
            assert _active(writer.conn) == 1
            vault.install(vault.Vault(b"v" * 32))
            writer.seal_index()
            assert _active(writer.conn) == 0
            sealed = writer.generation_token("result")
            assert sealed is not None and sealed[4] and sealed != before
            writer.unseal_index()
            after = writer.generation_token("result")
            assert after is not None and not after[4] and after != before and _active(writer.conn) == 0
    finally:
        nameindex.NAME_CACHE.clear()
        vault.install(None)
