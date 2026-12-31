"""An existing file ID cannot be displaced by a stale digest copy."""
from __future__ import annotations

from unittest.mock import patch

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_extract import _extract_text_job
from core.index_persist import store_prepared
from core.index_stats import IndexStats
from core.indexer import run_index
from core.scanner import FileEntry
from core.store import Store


def _entry(path):
    stamp = path.stat()
    return FileEntry(str(path), stamp.st_size, stamp.st_mtime, "text")


def test_verified_destination_skips_stale_digest_probe_preserving_both_ids(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    source = root / "old.txt"
    dest = root / "dest.txt"
    source.write_text("shared template " * 50)
    dest.write_text("previous destination " * 30)
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    embedder = HashingEmbedder()
    with Store(config.db_path, embedder.name, embedder.dim) as store:
        run_index([root], config, store, embedder, workers=1)
        stale_id = store.get_file(str(source))["id"]
        target_id = store.get_file(str(dest))["id"]
        store.set_note(stale_id, "old path note")
        store.set_note(target_id, "destination note")
        store.set_pin(target_id, True)
        store.commit()
        dest.write_text(source.read_text())
        source.unlink()
        with patch.object(store, "relocate_stale", side_effect=AssertionError("unnecessary SHA probe")):
            stats = run_index([root], config, store, embedder, workers=1)
        assert stats.indexed == 1 and stats.failed == 0
        assert store.get_file(str(dest))["id"] == target_id
        assert store.get_file(str(source))["id"] == stale_id
        assert store.notes_for([stale_id, target_id]) == {stale_id: "old path note", target_id: "destination note"}
        assert target_id in store.pinned_ids()


def test_deleted_destination_after_scan_still_recovers_stale_source_id(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    source = root / "old.txt"
    dest = root / "dest.txt"
    source.write_text("shared template " * 50)
    dest.write_text("previous destination " * 30)
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    embedder = HashingEmbedder()
    with Store(config.db_path, embedder.name, embedder.dim) as store:
        run_index([root], config, store, embedder, workers=1)
        stale_id = store.get_file(str(source))["id"]
        target_id = store.get_file(str(dest))["id"]
        store.set_note(stale_id, "recover me")
        dest.write_text(source.read_text())
        source.unlink()
        entry = _entry(dest)
        result = _extract_text_job(entry, config, embedder=embedder)
        # The scan thought destination existed but another write deleted its row.
        store.drop_file(target_id)
        store.commit()
        stats = IndexStats()
        assert store_prepared(entry, result, store, stats) == "same-content"
        assert store.get_file(str(dest))["id"] == stale_id
        assert store.notes_for([stale_id]) == {stale_id: "recover me"}
