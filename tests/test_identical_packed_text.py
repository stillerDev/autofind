"""Ordinary prepared updates retain exactly matching unsealed text blobs."""
from core import vault
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import index_single, run_index
from core.store import Store


def make_doc(tmp_path):
    root = tmp_path / "tree"
    root.mkdir()
    path = root / "sample.txt"
    normal = b"invoice searchable content\nsecond sample line\n" * 20
    path.write_bytes(normal.replace(b"\n", b"\r\n"))
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    return root, path, normal, config, HashingEmbedder()


def track_blob_deletions(store):
    store.conn.executescript("CREATE TABLE blob_deletions(hash BLOB); CREATE TRIGGER log_blob_delete AFTER DELETE ON file_texts BEGIN INSERT INTO blob_deletions VALUES(OLD.hash); END;")
    store.commit()


def test_normalized_line_ending_change_preserves_blob_but_force_rewrites(tmp_path):
    root, path, normal, config, e = make_doc(tmp_path)
    with Store(config.db_path, e.name, e.dim) as store:
        run_index([root], config, store, e, workers=1)
        old = store.get_file(str(path))
        fid = old["id"]
        store.set_note(fid, "keep note")
        store.set_pin(fid, True)
        store.commit()
        track_blob_deletions(store)
        path.write_bytes(normal)
        stats = run_index([root], config, store, e, workers=1)
        assert stats.indexed == 1 and not stats.failed
        new = store.get_file(str(path))
        assert new["id"] == fid and new["sha256"] != old["sha256"] and new["text_hash"] == old["text_hash"]
        assert store.conn.execute("SELECT COUNT(*) FROM blob_deletions").fetchone()[0] == 0
        assert store.notes_for([fid]) == {fid: "keep note"} and fid in store.pinned_ids()
        assert store.bm25("searchable", 10)
        index_single(store, e, path, config)  # force retains existing repack semantics
        assert store.conn.execute("SELECT COUNT(*) FROM blob_deletions").fetchone()[0] == 1
        assert store.file_text(fid) == normal.decode().strip()
        path.write_bytes(b"new normalized content" * 20)
        stats = run_index([root], config, store, e, workers=1)
        assert stats.indexed == 1 and not stats.failed
        assert store.conn.execute("SELECT COUNT(*) FROM blob_deletions").fetchone()[0] == 2
        assert store.conn.execute("SELECT COUNT(*) FROM file_texts").fetchone()[0] == 1


def test_normalized_blob_retention_rolls_back_metadata_and_fts_on_failure(tmp_path):
    root, path, normal, config, e = make_doc(tmp_path)
    with Store(config.db_path, e.name, e.dim) as store:
        run_index([root], config, store, e, workers=1)
        old = store.get_file(str(path))
        track_blob_deletions(store)
        store.conn.execute("CREATE TRIGGER reject_chunks BEFORE INSERT ON chunks BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
        store.commit()
        path.write_bytes(normal)
        stats = run_index([root], config, store, e, workers=1)
        assert stats.failed == 1 and not stats.indexed
        assert store.get_file(str(path))["sha256"] == old["sha256"]
        assert store.file_text(old["id"]) == normal.decode().strip()
        assert store.bm25("searchable", 10)
        assert store.conn.execute("SELECT COUNT(*) FROM blob_deletions").fetchone()[0] == 0


def test_sealed_normalized_update_preserves_existing_rewrite_semantics(tmp_path):
    root, path, normal, config, e = make_doc(tmp_path)
    prior = vault.current()
    try:
        vault.install(None)
        with Store(config.db_path, e.name, e.dim) as store:
            run_index([root], config, store, e, workers=1)
            vault.install(vault.Vault(b"s" * 32))
            store.seal_index()
            track_blob_deletions(store)
            path.write_bytes(normal)
            stats = run_index([root], config, store, e, workers=1)
            assert stats.indexed == 1 and not stats.failed
            assert store.conn.execute("SELECT COUNT(*) FROM blob_deletions").fetchone()[0] == 1
            row = store.get_file(str(path))
            assert store.file_text(row["id"]) == normal.decode().strip()
            assert all(vault.Vault.is_sealed(r[0]) for r in store.conn.execute("SELECT data FROM file_texts"))
    finally:
        vault.install(prior)
