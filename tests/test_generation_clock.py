"""Durable generation clocks: transactional external writes and cache coherence."""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from unittest.mock import patch

import numpy as np

from core import nameindex, packed_content, store_generation, vault
from core.embed import HashingEmbedder
from core.search import scoped_file_ids
from core.store import Store, VectorCache, _pack_text, clear_bm25_cache


def _add(store, e, path, text="invoice old"):
    fid = store.upsert_file(str(path), 100, 1, str(path), "text")
    store.replace_chunks(fid, [text], np.ones(e.dim, dtype=np.float32))
    return fid


def _tokens(store):
    return {d: store.generation_token(d) for d in (*store_generation.DOMAINS, "result")}


def test_clock_domains_external_writes_rollback_same_timestamp(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer:
        fid = _add(writer, e, tmp_path / "old.txt")
        writer.commit()
    with Store(db, e.name, e.dim, readonly=True) as reader, closing(sqlite3.connect(db)) as ext:
        initial = _tokens(reader)
        assert all(initial.values()) and len(store_generation._trigger_rows(ext)) == len(store_generation.TRIGGERS)
        ext.execute("INSERT INTO recent_searches VALUES ('history',1)")
        ext.commit()
        after = _tokens(reader)
        assert after["history"] != initial["history"]
        assert all(after[d] == initial[d] for d in initial if d != "history")
        ext.execute("UPDATE file_rows SET name='new.txt' WHERE id=?", (fid,))
        assert _tokens(reader) == after  # another reader observes committed state
        ext.rollback()
        assert _tokens(reader) == after
        # Same id/mtime/indexed_at, direct external SQL; clock must see rename.
        ext.execute("UPDATE file_rows SET name='new.txt' WHERE id=?", (fid,))
        ext.commit()
        renamed = _tokens(reader)
        assert renamed["names"] != after["names"] and renamed["result"] != after["result"]
        assert renamed["content"] == after["content"] and renamed["vectors"] == after["vectors"]
        ext.execute("UPDATE file_vectors SET bits=zeroblob(48) WHERE file_id=?", (fid,))
        ext.commit()
        changed_vector = _tokens(reader)
        assert changed_vector["vectors"] != renamed["vectors"] and changed_vector["content"] == renamed["content"]
        ext.execute("INSERT INTO pins VALUES (?, 1)", (fid,))
        ext.commit()
        pinned = _tokens(reader)
        assert pinned["personal"] != changed_vector["personal"] and pinned["result"] != changed_vector["result"]
        assert pinned["names"] == changed_vector["names"]
        ext.execute("UPDATE chunks SET start=start+1 WHERE file_id=?", (fid,))
        ext.commit()
        assert reader.generation_token("content") != pinned["content"]
    nameindex.NAME_CACHE.clear()


def test_legacy_readonly_no_migration_and_reinstall_epoch(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer:
        _add(writer, e, tmp_path / "old.txt")
        writer.commit()
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
    with Store(db, e.name, e.dim, readonly=True) as reader:
        assert reader.generation_token("result") is None
        assert not store_generation.tracking_present(reader.conn)
    with Store(db, e.name, e.dim) as writer:
        old = writer.generation_token("result")
        assert old is not None
    with closing(sqlite3.connect(db)) as ext:
        ext.execute("DROP TRIGGER af_gen1_file_rows_update")
        ext.execute("UPDATE file_rows SET name='changed.txt'")
        ext.commit()
    with Store(db, e.name, e.dim, readonly=True) as reader:
        assert reader.generation_token("result") is None
        assert store_generation.tracking_present(reader.conn)
    with Store(db, e.name, e.dim) as writer:
        new = writer.generation_token("result")
        assert new is not None and new[3] != old[3]  # lost interval forces new epoch


def test_names_same_timestamp_external_change_and_history_reuse(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
    monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    old = str(tmp_path / "old.txt")
    new = str(tmp_path / "new.txt")
    with Store(db, e.name, e.dim) as writer:
        fid = _add(writer, e, old)
        writer.commit()
    with Store(db, e.name, e.dim, readonly=True) as reader, closing(sqlite3.connect(db)) as ext:
        with patch.object(nameindex, "_stamps", return_value=(1, 1)):
            index = nameindex.load(reader)
            assert scoped_file_ids(reader, [old]) == {fid}
            ext.execute("INSERT INTO recent_searches VALUES ('history',1)")
            ext.commit()
            with patch.object(nameindex, "_build", side_effect=AssertionError("unnecessary rebuild")):
                assert nameindex.load(reader) is index
            ext.execute("UPDATE file_rows SET name='new.txt' WHERE id=?", (fid,))
            ext.commit()
            assert nameindex.load(reader) is not index
            assert scoped_file_ids(reader, [old]) == set()
            assert scoped_file_ids(reader, [new]) == {fid}
            nameindex.NAME_CACHE.clear()
            assert scoped_file_ids(reader, [new]) == {fid}  # disk fingerprint too
    nameindex.NAME_CACHE.clear()


def test_packed_clock_reuses_across_readers_and_invalidates_external_bytes(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
    monkeypatch.setenv("AUTOFIND_RAM_FILTER", "1")
    monkeypatch.setattr(packed_content, "MIN_CANDIDATES", 1)
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer:
        fid = _add(writer, e, tmp_path / "doc.txt", "invoice old")
        writer.commit()
    with Store(db, e.name, e.dim, readonly=True) as one, Store(db, e.name, e.dim, readonly=True) as two, closing(sqlite3.connect(db)) as ext:
        ids = np.asarray([fid], dtype=np.int64)
        with packed_content.LOCK, patch.object(packed_content, "exact_fingerprint", side_effect=AssertionError("clock needs no full digest")):
            packed_content.clear()
            assert packed_content.allowed_mask(one, ids, ["old"]).tolist() == [False]
            prior = packed_content._active
            ext.execute("INSERT INTO recent_searches VALUES ('history',1)")
            ext.commit()
            assert packed_content.allowed_mask(two, ids, ["old"]).tolist() == [False]
            assert packed_content._active is prior
            # Same hash and length, actual compressed bytes changed externally.
            _, raw, block, offsets, data = _pack_text("invoice new")
            ext.execute("UPDATE file_texts SET raw_len=?,block_size=?,offsets=?,data=?", (raw, block, offsets, data))
            ext.commit()
            assert packed_content.allowed_mask(two, ids, ["old"]) is None  # canonical fallback this query
            assert packed_content.allowed_mask(two, ids, ["old"]).tolist() == [True]
            assert packed_content.allowed_mask(two, ids, ["new"]).tolist() == [False]
            packed_content.clear()


def _wait_bm25(store):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        index = store.inram_bm25(wait=0.1)
        if index is not None:
            return index
        time.sleep(0.03)
    raise AssertionError("BM25 did not become ready")


def test_bm25_clock_same_timestamp_external_content_and_sidecar(tmp_path, monkeypatch):
    from core import store as store_mod
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
    monkeypatch.setattr(store_mod, "INRAM_BM25_MIN_CHUNKS", 1)
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer:
        _add(writer, e, tmp_path / "doc.txt", "olderword")
        writer.commit()
    try:
        with Store(db, e.name, e.dim, readonly=True, ram_bm25=True) as reader, closing(sqlite3.connect(db)) as ext:
            with patch.object(Store, "_stamps", return_value=(1, 1)):
                old = _wait_bm25(reader)
                assert old.search("olderword", 3)
                ext.execute("INSERT INTO recent_searches VALUES ('history',1)")
                ext.commit()
                assert reader.inram_bm25() is old
                _, raw, block, offsets, data = _pack_text("newerword")
                ext.execute("UPDATE file_texts SET raw_len=?,block_size=?,offsets=?,data=?", (raw, block, offsets, data))
                ext.commit()
                new = _wait_bm25(reader)
                assert new is not old and not new.search("olderword", 3) and new.search("newerword", 3)
                clear_bm25_cache()
                side = _wait_bm25(reader)
                assert side.search("newerword", 3) and not side.search("olderword", 3)
    finally:
        clear_bm25_cache()


def test_seal_and_unseal_change_result_token_and_disable_plaintext(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    try:
        vault.install(None)
        with Store(db, e.name, e.dim) as writer:
            _add(writer, e, tmp_path / "doc.txt")
            writer.commit()
            before = writer.generation_token("result")
            assert before and not before[4]
            vault.install(vault.Vault(b"v"*32))
            writer.seal_index()
            writer.commit()
            sealed = writer.generation_token("result")
            assert sealed and sealed[4] and sealed != before
            writer.unseal_index()
            writer.commit()
            after = writer.generation_token("result")
            assert after and not after[4] and after != before
        vault.install(None)
        with Store(db, e.name, e.dim, readonly=True, cache=VectorCache()) as reader:
            assert reader.generation_token("result") == after
    finally:
        nameindex.NAME_CACHE.clear()
        clear_bm25_cache()
        vault.install(None)


def test_repository_export_restore_and_schema_toggle(tmp_path, monkeypatch):
    from core import transfer
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
    e = HashingEmbedder()
    home = tmp_path / "home"
    home.mkdir()
    db = home / "index.db"
    archive = tmp_path / "backup.zip"
    before_name = str(tmp_path / "old.txt")
    with Store(db, e.name, e.dim) as writer:
        fid = _add(writer, e, before_name)
        writer.commit()
        original = writer.generation_token("result")
        assert original is not None
        assert scoped_file_ids(writer, [before_name]) == {fid}
    nameindex.NAME_CACHE.clear()
    transfer.export_index(db, archive)
    with Store(db, e.name, e.dim) as writer:
        writer.conn.execute("UPDATE file_rows SET name='changed.txt'")
        writer.commit()
        changed = writer.generation_token("result")
        assert changed != original
    transfer.import_index(archive, home, force=True)
    with Store(db, e.name, e.dim, readonly=True) as reader:
        restored = reader.generation_token("result")
        assert restored is not None and restored != original and restored != changed
        assert restored[1] != changed[1]  # atomic file replacement, same path
        assert scoped_file_ids(reader, [before_name]) == {fid}
        monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")
        assert reader.generation_token("result") is None
        monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
        assert reader.generation_token("result") == restored
        with closing(sqlite3.connect(db)) as ext:
            ext.execute("CREATE INDEX generation_test_index ON recent_searches(at)")
            ext.commit()
        ddl_changed = reader.generation_token("result")
        assert ddl_changed is not None and ddl_changed[2] != restored[2]
    nameindex.NAME_CACHE.clear()


def test_process_crash_rolls_back_generation(tmp_path, monkeypatch):
    import subprocess
    import sys
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer:
        _add(writer, e, tmp_path / "doc.txt")
        writer.commit()
        before = writer.generation_token("result")
    script = ("import os,sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('BEGIN IMMEDIATE'); "
              "c.execute(\"UPDATE file_rows SET name='not_committed.txt'\"); os._exit(23)")
    p = subprocess.run([sys.executable, "-c", script, str(db)], timeout=15)
    assert p.returncode == 23
    with Store(db, e.name, e.dim, readonly=True) as reader:
        assert reader.generation_token("result") == before
        assert reader.conn.execute("SELECT name FROM file_rows").fetchone()[0] == "doc.txt"
        assert reader.conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"

def test_shared_reader_clock_is_serialized_across_search_channels(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer:
        _add(writer, e, tmp_path / "old.txt")
    with Store(db, e.name, e.dim, readonly=True) as reader:
        want = reader.generation_token("result")
        assert want is not None
        with ThreadPoolExecutor(max_workers=8) as pool:
            got = list(pool.map(lambda _: reader.generation_token("result"), range(400)))
        assert all(token == want for token in got)


def test_clock_changed_during_vector_load_not_published(tmp_path, monkeypatch):
    from core import store_file_vectors

    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer:
        _add(writer, e, tmp_path / "file.txt")
    with Store(db, e.name, e.dim, readonly=True) as reader:
        key = reader.generation_token("vectors")
        assert key is not None
        store_file_vectors.clear()
        with patch.object(reader, "generation_token", side_effect=[key, None]):
            assert len(reader.packed_index()[0]) == 1
        assert store_file_vectors.CACHE["key"] is None
