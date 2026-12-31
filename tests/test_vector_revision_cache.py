"""Transactional vector-generation cache: history, external writers and fallback."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from core import store_file_vectors, vault
from core.embed import HashingEmbedder
from core.filevec import to_bits
from core.store import Store, VectorCache


def _bits(e, positive):
    return to_bits(np.full(e.dim, 1.0 if positive else -1.0, dtype=np.float32))


def _insert(store, e, path, positive=True):
    fid = store.upsert_file(str(path), 10, 1, str(path), "text")
    store.conn.execute(
        "INSERT INTO file_vectors VALUES (?, ?, ?)", (fid, e.dim, _bits(e, positive))
    )
    return fid


def test_history_revision_unchanged_external_mutations_and_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_VECTOR_REVISION", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer:
        a = _insert(writer, e, tmp_path / "a")
        b = _insert(writer, e, tmp_path / "b", False)
        writer.commit()
    q = np.ones(e.dim, dtype=np.float32) / np.sqrt(e.dim)
    with (
        Store(db, e.name, e.dim, readonly=True, cache=VectorCache()) as reader,
        sqlite3.connect(db) as external,
    ):
        key = reader._file_vector_revision_key()
        assert key is not None
        original_ids, original_bits = reader.packed_index()
        original = reader.knn(q, 2)
        external.execute("INSERT INTO recent_searches VALUES ('history', 1)")
        external.commit()
        assert reader._file_vector_revision_key() == key
        assert reader.packed_index()[1] is original_bits
        assert reader.knn(q, 2) == original
        external.execute("UPDATE file_vectors SET bits=? WHERE file_id=?", (_bits(e, False), a))
        external.rollback()
        assert reader._file_vector_revision_key() == key
        assert reader.packed_index()[1] is original_bits
        external.execute("UPDATE file_vectors SET bits=? WHERE file_id=?", (_bits(e, False), a))
        external.execute("UPDATE file_vectors SET bits=? WHERE file_id=?", (_bits(e, True), b))
        external.commit()
        assert reader._file_vector_revision_key() != key
        assert reader.knn(q, 2)[0][0] == b
        assert reader.packed_index()[1] is not original_bits
        external.execute("DELETE FROM file_vectors WHERE file_id=?", (a,))
        external.commit()
        assert reader.packed_index()[0].tolist() == [b]
        external.execute("INSERT INTO file_vectors VALUES (?, ?, ?)", (a, e.dim, _bits(e, True)))
        external.commit()
        assert reader.packed_index()[0].tolist() == original_ids.tolist()
    store_file_vectors.clear()


def test_old_readonly_schema_no_install_and_trigger_drop_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_VECTOR_REVISION", "0")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer:
        _insert(writer, e, tmp_path / "a")
        writer.commit()
    monkeypatch.setenv("AUTOFIND_VECTOR_REVISION", "1")
    with Store(db, e.name, e.dim, readonly=True) as reader:
        assert reader._file_vector_revision_key() is None
        assert not store_file_vectors._trigger_rows(reader.conn)
        assert len(reader.packed_index()[0]) == 1
    with Store(db, e.name, e.dim) as writer:
        assert len(store_file_vectors._trigger_rows(writer.conn)) == 3
    with Store(db, e.name, e.dim, readonly=True) as reader, sqlite3.connect(db) as external:
        assert reader._file_vector_revision_key() is not None
        external.execute("DROP TRIGGER af_filevec_revision_update")
        external.commit()
        assert reader._file_vector_revision_key() is None
        assert len(reader.packed_index()[0]) == 1
    store_file_vectors.clear()


def test_backup_same_revision_and_file_replacement_invalidate(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_VECTOR_REVISION", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    clone = tmp_path / "clone.db"
    with Store(db, e.name, e.dim) as writer:
        fid = _insert(writer, e, tmp_path / "a")
        writer.commit()
    with closing(sqlite3.connect(db)) as src, closing(sqlite3.connect(clone)) as dest:
        src.backup(dest)
    # Two branches share epoch and get the same revision number, but differ in bits.
    for path, positive in ((db, True), (clone, False)):
        with closing(sqlite3.connect(path)) as external:
            external.execute(
                "UPDATE file_vectors SET bits=? WHERE file_id=?", (_bits(e, positive), fid)
            )
            external.commit()
    with Store(db, e.name, e.dim, readonly=True) as reader:
        old_key = reader._file_vector_revision_key()
        old_bits = reader.packed_index()[1].copy()
        with closing(sqlite3.connect(clone)) as src, closing(sqlite3.connect(db)) as dest:
            src.backup(dest)
        new_key = reader._file_vector_revision_key()
        assert new_key is not None and new_key != old_key
        assert not np.array_equal(old_bits, reader.packed_index()[1])
    # Replace the database by filesystem identity with no reader open.
    before = new_key
    replacement = tmp_path / "replacement.db"
    with closing(sqlite3.connect(db)) as src, closing(sqlite3.connect(replacement)) as dest:
        src.backup(dest)
    os.replace(replacement, db)
    with Store(db, e.name, e.dim, readonly=True) as reader:
        after = reader._file_vector_revision_key()
        assert after is not None and after != before
        assert not np.array_equal(old_bits, reader.packed_index()[1])
    store_file_vectors.clear()


def test_seal_and_loaded_vault_refuse_revision_and_eviction_clears(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_VECTOR_REVISION", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    try:
        vault.install(None)
        with Store(db, e.name, e.dim) as writer:
            _insert(writer, e, tmp_path / "a")
            writer.commit()
        cache = VectorCache()
        with Store(db, e.name, e.dim, readonly=True, cache=cache) as reader:
            assert reader._file_vector_revision_key() is not None
            reader.packed_index()
            assert store_file_vectors.CACHE["bits"] is not None
            cache.clear()
            assert store_file_vectors.CACHE["bits"] is None
            vault.install(vault.Vault(b"v" * 32))
            assert reader._file_vector_revision_key() is None
        with Store(db, e.name, e.dim) as writer:
            writer.seal_index()
        vault.install(None)
        with Store(db, e.name, e.dim, readonly=True) as reader:
            assert reader.sealed and reader._file_vector_revision_key() is None
            assert len(reader.packed_index()[0]) == 1
    finally:
        vault.install(None)
        store_file_vectors.clear()


def test_changed_generation_during_load_not_published(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")  # legacy revision-key path
    monkeypatch.setenv("AUTOFIND_VECTOR_REVISION", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer:
        _insert(writer, e, tmp_path / "a")
        writer.commit()
    with Store(db, e.name, e.dim, readonly=True) as reader:
        key = reader._file_vector_revision_key()
        assert key is not None
        store_file_vectors.clear()
        with patch.object(reader, "_file_vector_revision_key", side_effect=[key, None]):
            assert len(reader.packed_index()[0]) == 1
        assert store_file_vectors.CACHE["key"] is None


@pytest.mark.parametrize("with_cache",[False,True])
def test_legacy_vector_cache_same_mtime_commit_fresh(tmp_path,monkeypatch,with_cache):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK","0")
    monkeypatch.setenv("AUTOFIND_VECTOR_REVISION","0")
    e=HashingEmbedder()
    db=tmp_path/"fixture.db"
    cache=VectorCache() if with_cache else None
    with Store(db,e.name,e.dim) as writer:
        a=_insert(writer,e,tmp_path/"a",True)
        b=_insert(writer,e,tmp_path/"b",False)
        writer.commit()
        q=np.ones(e.dim,dtype=np.float32)
        with Store(db,e.name,e.dim,readonly=True,cache=cache) as reader:
            assert reader.knn(q,2)[0][0]==a
            paths=[db,Path(str(db)+"-wal")]
            stamps=[path.stat() for path in paths]
            writer.conn.execute("UPDATE file_vectors SET bits=? WHERE file_id=?",(_bits(e,False),a))
            writer.conn.execute("UPDATE file_vectors SET bits=? WHERE file_id=?",(_bits(e,True),b))
            writer.commit()
            for path,stat in zip(paths,stamps):
                os.utime(path,ns=(stat.st_atime_ns,stat.st_mtime_ns))
                assert path.stat().st_mtime_ns==stat.st_mtime_ns
            assert reader.knn(q,2)[0][0]==b
            assert reader.packed_index()[1] is reader.packed_index()[1]
    store_file_vectors.clear()


def test_legacy_writable_vector_reads_follow_uncommitted_and_rollback(tmp_path,monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK","0")
    monkeypatch.setenv("AUTOFIND_VECTOR_REVISION","0")
    e=HashingEmbedder()
    db=tmp_path/"fixture.db"
    store_file_vectors.clear()
    with Store(db,e.name,e.dim,cache=VectorCache()) as writer:
        a=_insert(writer,e,tmp_path/"a",True)
        b=_insert(writer,e,tmp_path/"b",False)
        writer.commit()
        q=np.ones(e.dim,dtype=np.float32)
        assert writer.knn(q,2)[0][0]==a
        writer.conn.execute("UPDATE file_vectors SET bits=? WHERE file_id=?",(_bits(e,False),a))
        writer.conn.execute("UPDATE file_vectors SET bits=? WHERE file_id=?",(_bits(e,True),b))
        assert writer.knn(q,2)[0][0]==b
        writer.conn.rollback()
        assert writer.knn(q,2)[0][0]==a
        assert store_file_vectors.CACHE["key"] is None


def test_legacy_reader_cache_never_shares_unrelated_connection_versions(tmp_path,monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK","0")
    monkeypatch.setenv("AUTOFIND_VECTOR_REVISION","0")
    e=HashingEmbedder()
    db=tmp_path/"fixture.db"
    with Store(db,e.name,e.dim) as writer:
        a=_insert(writer,e,tmp_path/"a",True)
        writer.commit()
        with Store(db,e.name,e.dim,readonly=True) as old:
            original=old.packed_index()[1].copy()
            old_version=old.conn.execute("PRAGMA data_version").fetchone()[0]
        paths=[db,Path(str(db)+"-wal")]
        stamps=[path.stat() for path in paths]
        writer.conn.execute("UPDATE file_vectors SET bits=? WHERE file_id=?",(_bits(e,False),a))
        writer.commit()
        for path,stat in zip(paths,stamps):
            os.utime(path,ns=(stat.st_atime_ns,stat.st_mtime_ns))
        with Store(db,e.name,e.dim,readonly=True) as new:
            assert new.conn.execute("PRAGMA data_version").fetchone()[0]==old_version
            assert not np.array_equal(new.packed_index()[1],original)
    store_file_vectors.clear()
