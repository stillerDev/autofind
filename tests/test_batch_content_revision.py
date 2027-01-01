"""Opt-in deferred content revision writes one marker per transaction."""
from __future__ import annotations

import pytest

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import run_index
from core.store import Store


def revision(store):
    row = store.conn.execute(
        "SELECT value FROM meta WHERE key='bm25_content_revision'"
    ).fetchone()
    return row[0] if row else None


def count_revision_writes(store, action):
    writes = []

    def trace(sql):
        if sql.lstrip().upper().startswith("INSERT INTO META(KEY,VALUE) VALUES('BM25_CONTENT_REVISION'"):
            writes.append(sql)

    store.conn.set_trace_callback(trace)
    try:
        action()
    finally:
        store.conn.set_trace_callback(None)
    return len(writes)


def test_default_mode_still_writes_revision_per_change(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOFIND_BATCH_CONTENT_REVISION", raising=False)
    with Store(tmp_path / "index.db") as store:
        fid = store.upsert_file(str(tmp_path / "a.txt"), 10, 1, b"a", "text")
        store.commit()
        before = revision(store)

        def change():
            store.replace_chunks(fid, "first body")
            assert revision(store) != before  # visible inside the transaction

        assert count_revision_writes(store, change) == 1
        store.commit()


def test_batched_revision_writes_once_per_transaction_and_flushes_on_read(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_BATCH_CONTENT_REVISION", "1")
    with Store(tmp_path / "index.db") as store:
        ids = [
            store.upsert_file(str(tmp_path / f"{n}.txt"), 10, 1, f"k{n}", "text")
            for n in range(6)
        ]
        store.replace_chunks(ids[0], "seed body")
        store.commit()
        before = revision(store)
        assert before is not None

        writes = []

        def trace(sql, writes=writes):
            if sql.lstrip().upper().startswith("INSERT INTO META(KEY,VALUE) VALUES('BM25_CONTENT_REVISION'"):
                writes.append(sql)

        store.conn.set_trace_callback(trace)
        try:
            for n, fid in enumerate(ids):
                store.replace_chunks(fid, f"invoice body {n}")
            store.drop_file(ids[-1])
            # Raw SQL inside the transaction still sees the committed marker;
            # Store readers flush the pending advance first.
            assert revision(store) == before
            flushed = store.get_meta("bm25_content_revision")
            assert flushed is not None and int(flushed) > int(before)
            assert len(writes) == 1
            assert store._chunks_fingerprint()[3] == int(flushed)
            store.replace_chunks(ids[0], "second invoice body")
            assert len(writes) == 1  # dirty again, not written yet
            store.commit()
        finally:
            store.conn.set_trace_callback(None)
        assert len(writes) == 2
        committed = revision(store)
        assert int(committed) > int(before)
        assert store._chunks_fingerprint()[3] == int(committed)


def test_rollback_discards_pending_revision_advance(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_BATCH_CONTENT_REVISION", "1")
    with Store(tmp_path / "index.db") as store:
        fid = store.upsert_file(str(tmp_path / "a.txt"), 10, 1, b"a", "text")
        store.replace_chunks(fid, "original body")
        store.commit()
        before = revision(store)

        store.replace_chunks(fid, "rolled back body")
        store.rollback()
        assert revision(store) == before
        assert store._content_revision_dirty is False

        def commit_only():
            store.commit()

        assert count_revision_writes(store, commit_only) == 0
        assert revision(store) == before


def test_savepoint_rollback_keeps_over_advance_harmless(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_BATCH_CONTENT_REVISION", "1")
    with Store(tmp_path / "index.db") as store:
        fid = store.upsert_file(str(tmp_path / "a.txt"), 10, 1, b"a", "text")
        store.replace_chunks(fid, "original body")
        store.commit()
        before = revision(store)
        assert before is not None
        with pytest.raises(RuntimeError, match="abort"):
            with store.file_savepoint():
                store.replace_chunks(fid, "rejected body")
                raise RuntimeError("abort")
        store.commit()
        # The failed file keeps its committed body, while the marker moved on.
        assert store.file_text(fid) == "original body"
        assert int(revision(store)) > int(before)


def test_batched_revision_index_matches_per_change_index(tmp_path, monkeypatch):
    root = tmp_path / "tree"
    root.mkdir()
    for number in range(10):
        (root / f"doc{number}.txt").write_bytes(f"invoice alpha line {number}\n".encode() * 12)
    embedder = HashingEmbedder()
    results = {}
    for arm in ("off", "on"):
        if arm == "on":
            monkeypatch.setenv("AUTOFIND_BATCH_FILE_WRITES", "1")
            monkeypatch.setenv("AUTOFIND_BATCH_CONTENT_REVISION", "1")
        else:
            monkeypatch.delenv("AUTOFIND_BATCH_FILE_WRITES", raising=False)
            monkeypatch.delenv("AUTOFIND_BATCH_CONTENT_REVISION", raising=False)
        config = IndexConfig(home=tmp_path / arm, ocr_enabled=False)
        with Store(config.db_path, embedder.name, embedder.dim) as store:
            writes = []

            def trace(sql, writes=writes):
                if sql.lstrip().upper().startswith("INSERT INTO META(KEY,VALUE) VALUES('BM25_CONTENT_REVISION'"):
                    writes.append(sql)

            store.conn.set_trace_callback(trace)
            stats = run_index([root], config, store, embedder, workers=1)
            store.conn.set_trace_callback(None)
            rows = [tuple(row) for row in store.conn.execute(
                "SELECT d.path, f.name, f.size, hex(f.sha256), f.text_hash, c.ord, c.start, c.len "
                "FROM file_rows f JOIN dirs d ON d.dir_id=f.dir_id "
                "JOIN chunks c ON c.file_id=f.id ORDER BY d.path, f.name, c.ord"
            )]
            results[arm] = (stats.indexed, stats.failed, rows, len(writes), revision(store))
    assert results["on"][:2] == results["off"][:2] == (10, 0)
    assert results["on"][2] == results["off"][2]
    assert results["on"][3] < results["off"][3]
    assert results["on"][3] == 1
    assert results["on"][4] and results["off"][4]
