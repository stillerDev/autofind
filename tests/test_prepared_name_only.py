"""Name-only inserts can speculate on absence, but conflicts must clean content."""
from __future__ import annotations

from unittest.mock import patch

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_persist import store_prepared
from core.index_stats import IndexStats
from core.scanner import FileEntry
from core.store import Store


def _entry(tmp_path):
    p = tmp_path / "file.mp4"
    p.write_bytes(b"synthetic media fixture" * 20)
    stat = p.stat()
    return FileEntry(str(p), stat.st_size, stat.st_mtime, "other")


def test_fresh_name_only_insert_skips_path_lookup(tmp_path):
    entry = _entry(tmp_path)
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    embedder = HashingEmbedder()
    with Store(config.db_path, embedder.name, embedder.dim) as store:
        store.mark_new(entry.path)
        stats = IndexStats()
        with patch.object(store, "get_file", side_effect=AssertionError("unexpected metadata lookup")):
            assert store_prepared(entry, {"status": "name-only"}, store, stats) == "name-only"
        assert stats.indexed == 1 and not store.is_new(entry.path)
        row = store.get_file(entry.path)
        assert row["kind"] == "other" and row["text_hash"] is None


def test_stale_new_name_only_hint_clears_derived_data_and_preserves_personal_id(tmp_path):
    entry = _entry(tmp_path)
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    embedder = HashingEmbedder()
    with Store(config.db_path, embedder.name, embedder.dim) as store:
        file_id = store.upsert_file(entry.path, entry.size, entry.mtime, b"old hash", "text")
        content = "previous version had searchable content"
        store.replace_chunks(file_id, content)
        store.set_note(file_id, "keep me")
        store.set_pin(file_id, True)
        store.commit()
        store.mark_new(entry.path)  # a stale scan hint, before the competing insert was seen
        stats = IndexStats()
        assert store_prepared(entry, {"status": "name-only"}, store, stats) == "name-only"
        assert stats.indexed == 1 and not store.is_new(entry.path)
        row = store.get_file(entry.path)
        assert row["id"] == file_id and row["kind"] == "other" and row["text_hash"] is None
        assert store.conn.execute("SELECT COUNT(*) FROM chunks WHERE file_id=?", (file_id,)).fetchone()[0] == 0
        assert store.notes_for([file_id]) == {file_id: "keep me"} and file_id in store.pinned_ids()
