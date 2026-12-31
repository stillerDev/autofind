"""Explicit deep compaction preserves search, sealed state and error safety."""
from __future__ import annotations

import sqlite3
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from core.applock import release, try_acquire
from core.cli import _cmd_compact, _parse_cli_args
from core.config import IndexConfig
from core.store import Store


def insert(store: Store, path: Path, text: str) -> int:
    fid = store.upsert_file(str(path), len(text), 1, path.name, "text")
    store.replace_chunks(fid, text, fresh=True)
    store.commit()
    return fid


def snapshot(path: Path):
    with Store(path, readonly=True) as store:
        files = [tuple(row) for row in store.conn.execute("SELECT id,path,text_hash FROM files ORDER BY id")]
        scores = {q: store.bm25(q, 100) for q in ("invoice", "oldtoken", "newtoken", "sample")}
        return files, scores


def test_deep_compact_preserves_exact_scores_and_reduces_file(tmp_path, capsys):
    config = IndexConfig(home=tmp_path / "home")
    path = tmp_path / "index.db"
    with Store(path) as store:
        ids = []
        for i in range(60):
            ids.append(insert(store, tmp_path / f"doc{i}.txt", (f"invoice oldtoken sample {i:03} " * 100)))
        for fid in ids:
            store.replace_chunks(fid, (f"invoice newtoken sample {fid:03} " * 100))
        store.commit()
        for fid in ids[::2]:
            store.drop_file(fid)
        store.commit()
    before = snapshot(path)
    original_size = path.stat().st_size
    assert _parse_cli_args(["compact", "--deep"]).deep
    assert not _parse_cli_args(["compact"]).deep
    assert _cmd_compact(Namespace(deep=True), config, path) == 0
    assert snapshot(path) == before
    assert path.stat().st_size <= original_size
    assert "bytes" in capsys.readouterr().out
    assert not Path(str(path) + "-wal").exists() or Path(str(path) + "-wal").stat().st_size == 0
    with Store(path) as store:
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_compact_refuses_busy_profile(tmp_path, capsys):
    config = IndexConfig(home=tmp_path / "home")
    path = tmp_path / "index.db"
    with Store(path) as store:
        insert(store, tmp_path / "doc.txt", "invoice")
    before = snapshot(path)
    lock = try_acquire(config.home)
    assert lock is not None
    try:
        assert _cmd_compact(Namespace(deep=True), config, path) == 1
        assert "close AutoFind" in capsys.readouterr().err
        assert snapshot(path) == before
    finally:
        release(lock)


def test_deep_compact_does_not_create_plaintext_fts_in_sealed_index(tmp_path):
    config = IndexConfig(home=tmp_path / "home")
    path = tmp_path / "index.db"
    # Model the existing sealed schema: FTS is absent and sealed metadata set.
    # No actual plaintext payload is inserted in this fixture.
    with Store(path) as store:
        store.conn.execute("DROP TABLE chunks_vocab")
        store.conn.execute("DROP TABLE chunks_fts")
        store.set_meta("sealed", "1")
    assert _cmd_compact(Namespace(deep=True), config, path) == 0
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='chunks_fts'").fetchone() is None
        assert conn.execute("SELECT value FROM meta WHERE key='sealed'").fetchone()[0] == "1"


def test_failed_fts_optimize_rolls_back_and_releases_lock(tmp_path, capsys):
    config = IndexConfig(home=tmp_path / "home")
    path = tmp_path / "index.db"
    with Store(path) as store:
        insert(store, tmp_path / "doc.txt", "invoice sample")
    before = snapshot(path)
    store = Store(path)
    def authorize(action, arg1, arg2, database, source):
        if action == sqlite3.SQLITE_INSERT and arg1 == "chunks_fts":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    store.conn.set_authorizer(authorize)
    with patch("core.cli._open_store", return_value=store):
        assert _cmd_compact(Namespace(deep=True), config, path) == 1
    assert "compact failed" in capsys.readouterr().err
    assert snapshot(path) == before
    lock = try_acquire(config.home)
    assert lock is not None
    release(lock)


def test_busy_wal_refuses_maintenance_before_fts_merge(tmp_path, capsys):
    config = IndexConfig(home=tmp_path / "home")
    path = tmp_path / "index.db"
    store = Store(path)
    store.conn.execute("PRAGMA busy_timeout=25")
    insert(store, tmp_path / "prior.txt", "invoice sample")
    reader = sqlite3.connect(path)
    try:
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
        insert(store, tmp_path / "new.txt", "invoice newtoken")
        with patch("core.cli._open_store", return_value=store):
            assert _cmd_compact(Namespace(deep=True), config, path) == 1
        assert "WAL is in use" in capsys.readouterr().err
        assert reader.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
    finally:
        reader.close()
    with Store(path) as reopened:
        assert reopened.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2
        assert reopened.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
