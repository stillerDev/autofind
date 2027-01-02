"""Non-image prepared documents retain only proven matching packed bytes."""
from __future__ import annotations

import random
import sqlite3
import zipfile
import zlib

import pytest

from core import vault
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import index_single, run_index
from core.store import Store


def _large_body():
    rng = random.Random(117)
    return b"".join(b"# " + bytes(rng.choices(b"abcdefghijklmnopqrstuvwxyz0123456789", k=128)) + b"\n"
                    for _ in range(120))


def _track(store):
    store.conn.executescript("CREATE TABLE blob_deletions(hash BLOB); "
                             "CREATE TRIGGER log_blob_delete AFTER DELETE ON file_texts "
                             "BEGIN INSERT INTO blob_deletions VALUES(OLD.hash); END;")
    store.commit()


def _deletions(store):
    return store.conn.execute("SELECT COUNT(*) FROM blob_deletions").fetchone()[0]


def _symbols(store, file_id):
    return [tuple(row) for row in store.conn.execute(
        "SELECT name,kind,line FROM symbols WHERE file_id=? ORDER BY id", (file_id,))]


@pytest.mark.parametrize("flag", ["0", "1"])
def test_code_newlines_and_zip_metadata_keep_exact_blob_and_personal_rows(tmp_path, monkeypatch, flag):
    monkeypatch.setenv("AUTOFIND_RETAIN_VERIFIED_BLOB", flag)
    root = tmp_path / "tree"
    root.mkdir()
    code = root / "sample.py"
    normal = b"def task():\n    return 'invoice searchable sample'\n" + _large_body()
    code.write_bytes(normal.replace(b"\n", b"\r\n"))
    archive = root / "report.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("report.txt", b"invoice searchable archive content\n" + _large_body())
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    with Store(config.db_path, encoder.name, encoder.dim) as store:
        assert run_index([root], config, store, encoder, workers=1).indexed == 2
        assert all(row[0] >= 4096 for row in store.conn.execute("SELECT length(data) FROM file_texts"))
        old = [store.get_file(str(path)) for path in (code, archive)]
        code_id, archive_id = (row["id"] for row in old)
        symbols = _symbols(store, code_id)
        assert symbols
        store.set_note(archive_id, "keep note")
        store.set_pin(code_id, True)
        store.commit()
        _track(store)
        code.write_bytes(normal)
        with archive.open("ab") as handle:
            handle.write(b"metadata change")
        stats = run_index([root], config, store, encoder, workers=1)
        assert stats.indexed == 2 and not stats.failed
        new = [store.get_file(str(path)) for path in (code, archive)]
        for before, after in zip(old, new, strict=True):
            assert before["id"] == after["id"] and before["sha256"] != after["sha256"]
            assert before["text_hash"] == after["text_hash"]
        expected = 0 if flag == "1" else 2
        assert _deletions(store) == expected
        assert _symbols(store, code_id) == symbols
        assert store.notes_for([archive_id]) == {archive_id: "keep note"}
        assert code_id in store.pinned_ids() and store.bm25("searchable", 10)
        index_single(store, encoder, code, config)
        assert _deletions(store) == expected + 1  # force retains the old rewrite semantics
        code.write_bytes(normal + b"# changed text\n")
        assert run_index([root], config, store, encoder, workers=1).indexed == 1
        assert _deletions(store) == expected + 2


@pytest.mark.parametrize("damage", ["legacy", "corrupt", "missing"])
def test_matching_hash_with_unverified_layout_still_rewrites(tmp_path, monkeypatch, damage):
    monkeypatch.setenv("AUTOFIND_RETAIN_VERIFIED_BLOB", "1")
    root = tmp_path / "tree"
    root.mkdir()
    code = root / "legacy.py"
    normal = b"def sample():\n    return 'searchable invoice'\n" + _large_body()
    code.write_bytes(normal.replace(b"\n", b"\r\n"))
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    with Store(config.db_path, encoder.name, encoder.dim) as store:
        run_index([root], config, store, encoder, workers=1)
        old = store.get_file(str(code))
        document = store.file_text(old["id"])
        if damage == "legacy":
            store.conn.execute("UPDATE file_texts SET block_size=0,offsets=x'',data=? WHERE hash=?",
                               (zlib.compress(document.encode()), old["text_hash"]))
        elif damage == "corrupt":
            store.conn.execute("UPDATE file_texts SET data=x'00' WHERE hash=?", (old["text_hash"],))
        else:
            store.conn.execute("DELETE FROM file_texts WHERE hash=?", (old["text_hash"],))
        store.commit()
        _track(store)
        code.write_bytes(normal)
        assert run_index([root], config, store, encoder, workers=1).indexed == 1
        assert _deletions(store) == (0 if damage == "missing" else 1)
        assert store.file_text(old["id"]) == document
        assert store.conn.execute("SELECT block_size FROM file_texts").fetchone()[0] > 0


def test_sealed_code_keeps_reencrypting(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_RETAIN_VERIFIED_BLOB", "1")
    root = tmp_path / "tree"
    root.mkdir()
    code = root / "secure.py"
    normal = b"def sample():\n    return 'searchable invoice'\n" + _large_body()
    code.write_bytes(normal.replace(b"\n", b"\r\n"))
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    prior = vault.current()
    try:
        vault.install(None)
        with Store(config.db_path, encoder.name, encoder.dim) as store:
            run_index([root], config, store, encoder, workers=1)
            vault.install(vault.Vault(b"s" * 32))
            store.seal_index()
            _track(store)
            code.write_bytes(normal)
            assert run_index([root], config, store, encoder, workers=1).indexed == 1
            assert _deletions(store) == 1
            assert all(vault.Vault.is_sealed(row[0]) for row in store.conn.execute("SELECT data FROM file_texts"))
    finally:
        vault.install(prior)


def test_small_blob_uses_original_rewrite_path(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_RETAIN_VERIFIED_BLOB", "1")
    root = tmp_path / "tree"
    root.mkdir()
    code = root / "small.py"
    normal = b"def task():\n    return 'invoice'\n"
    code.write_bytes(normal.replace(b"\n", b"\r\n"))
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    with Store(config.db_path, encoder.name, encoder.dim) as store:
        run_index([root], config, store, encoder, workers=1)
        assert store.conn.execute("SELECT length(data) FROM file_texts").fetchone()[0] < 4096
        _track(store)
        code.write_bytes(normal)
        assert run_index([root], config, store, encoder, workers=1).indexed == 1
        assert _deletions(store) == 1


def test_failed_rewrite_rolls_back_blob_and_postings(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_RETAIN_VERIFIED_BLOB", "1")
    root = tmp_path / "tree"
    root.mkdir()
    code = root / "sample.py"
    normal = b"def task():\n    return 'invoice searchable sample'\n" + _large_body()
    code.write_bytes(normal.replace(b"\n", b"\r\n"))
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    with Store(config.db_path, encoder.name, encoder.dim) as store:
        assert run_index([root], config, store, encoder, workers=1).indexed == 1
        before = store.get_file(str(code))
        blob = tuple(store.conn.execute("SELECT * FROM file_texts").fetchone())
        bm25 = store.bm25("invoice", 10)
        store.conn.execute("CREATE TRIGGER reject_update BEFORE INSERT ON chunks "
                           "BEGIN SELECT RAISE(ABORT, 'synthetic rejection'); END;")
        store.commit()
        code.write_bytes(normal)
        stats = run_index([root], config, store, encoder, workers=1)
        assert stats.failed == 1 and not stats.indexed
        assert store.get_file(str(code))["sha256"] == before["sha256"]
        assert tuple(store.conn.execute("SELECT * FROM file_texts").fetchone()) == blob
        assert store.bm25("invoice", 10) == bm25
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_concurrent_reader_sees_committed_blob_and_metadata_only(tmp_path, monkeypatch):
    from core.index_extract import _extract_text_job
    from core.index_persist import store_prepared
    from core.index_stats import IndexStats
    from core.scanner import FileEntry

    monkeypatch.setenv("AUTOFIND_RETAIN_VERIFIED_BLOB", "1")
    root = tmp_path / "tree"
    root.mkdir()
    code = root / "sample.py"
    normal = b"def task():\n    return 'invoice searchable sample'\n" + _large_body()
    code.write_bytes(normal.replace(b"\n", b"\r\n"))
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    with Store(config.db_path, encoder.name, encoder.dim) as store:
        assert run_index([root], config, store, encoder, workers=1).indexed == 1
        committed = store.get_file(str(code))["sha256"]
        blob = tuple(store.conn.execute("SELECT * FROM file_texts").fetchone())
        code.write_bytes(normal)
        stamp = code.stat()
        entry = FileEntry(str(code), stamp.st_size, stamp.st_mtime, "code")
        result = _extract_text_job(entry, config, embedder=encoder)
        reader = sqlite3.connect(config.db_path)
        try:
            assert store_prepared(entry, result, store, IndexStats(), False) == "index"
            assert store.get_file(str(code))["sha256"] != committed
            assert reader.execute("SELECT sha256 FROM file_rows").fetchone()[0] == committed
            assert reader.execute("SELECT * FROM file_texts").fetchone() == blob
            store.commit()
            assert reader.execute("SELECT sha256 FROM file_rows").fetchone()[0] != committed
            assert reader.execute("SELECT * FROM file_texts").fetchone() == blob
        finally:
            reader.close()


def test_blob_changed_by_chunk_cleanup_is_not_treated_as_verified(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_RETAIN_VERIFIED_BLOB", "1")
    root = tmp_path / "tree"
    root.mkdir()
    code = root / "sample.py"
    normal = b"def task():\n    return 'invoice searchable sample'\n" + _large_body()
    code.write_bytes(normal.replace(b"\n", b"\r\n"))
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    with Store(config.db_path, encoder.name, encoder.dim) as store:
        assert run_index([root], config, store, encoder, workers=1).indexed == 1
        expected = tuple(store.conn.execute("SELECT * FROM file_texts").fetchone())
        # Prove equality is tested after chunk/vector cleanup, not near the
        # outside metadata refresh earlier in the savepoint.
        store.conn.execute("CREATE TRIGGER damage_blob AFTER DELETE ON chunks "
                           "BEGIN UPDATE file_texts SET data=x'00'; END;")
        store.commit()
        _track(store)
        code.write_bytes(normal)
        assert run_index([root], config, store, encoder, workers=1).indexed == 1
        assert _deletions(store) == 1
        assert tuple(store.conn.execute("SELECT * FROM file_texts").fetchone()) == expected


def test_shared_content_still_has_one_blob_after_rewrite(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_RETAIN_VERIFIED_BLOB", "1")
    root = tmp_path / "tree"
    root.mkdir()
    one, two = root / "one.py", root / "two.py"
    normal = b"def task():\n    return 'invoice searchable sample'\n" + _large_body()
    one.write_bytes(normal.replace(b"\n", b"\r\n"))
    two.write_bytes(normal)
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    with Store(config.db_path, encoder.name, encoder.dim) as store:
        assert run_index([root], config, store, encoder, workers=1).indexed == 2
        assert store.conn.execute("SELECT COUNT(*) FROM file_texts").fetchone()[0] == 1
        expected = tuple(store.conn.execute("SELECT * FROM file_texts").fetchone())
        _track(store)
        one.write_bytes(normal)
        assert run_index([root], config, store, encoder, workers=1).indexed == 1
        assert _deletions(store) == 0
        assert tuple(store.conn.execute("SELECT * FROM file_texts").fetchone()) == expected
        assert store.get_file(str(one))["text_hash"] == store.get_file(str(two))["text_hash"]
