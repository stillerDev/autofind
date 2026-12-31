"""Only in-bounds unknown files may defer sniffing to the index coordinator."""
import os
import sqlite3
from unittest.mock import patch

from core import scanner
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_scan import scan_entries
from core.indexer import run_index
from core.store import Store


def make(path, data):
    previous = path.stat().st_mtime if path.exists() else None
    path.write_bytes(data)
    if previous is not None:
        os.utime(path, (previous + 5, previous + 5))
    return path


def test_unchanged_unknown_files_are_not_opened_for_classification(tmp_path):
    root = tmp_path / "tree"
    root.mkdir()
    readme = make(root / "README", b"indexable invoice sample " * 20)
    binary = make(root / "unknown.bin", b"\x00binary payload\x01" * 20)
    make(root / "known.txt", b"known text " * 20)
    make(root / "video.mp4", b"media payload " * 20)
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    e = HashingEmbedder()
    with Store(config.db_path, e.name, e.dim) as store:
        assert run_index([root], config, store, e, workers=1).indexed == 4
        assert store.get_file(str(readme))["kind"] == "text"
        assert store.get_file(str(binary))["kind"] == "other"
        changes = store.conn.total_changes
        with patch.object(scanner, "_is_probably_text", side_effect=AssertionError("unchanged unknown path was opened")):
            stats = run_index([root], config, store, e, workers=1)
            assert stats.skipped == 4 and stats.indexed == stats.failed == 0
            # Even if the metadata batch query fails, the indexed path lookup
            # retains the same proof and does not read the file's body.
            with patch.object(store, "file_stats_batch", side_effect=sqlite3.OperationalError("synthetic batch failure")):
                stats = run_index([root], config, store, e, workers=1)
                assert stats.skipped == 4 and not stats.failed
        assert store.conn.total_changes == changes


def test_changed_unknown_paths_resolve_real_kind_before_persistence(tmp_path):
    root = tmp_path / "tree"
    root.mkdir()
    text = make(root / "README", b"old searchable content " * 20)
    binary = make(root / "unknown.bin", b"\x00binary payload\x01" * 20)
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    e = HashingEmbedder()
    with Store(config.db_path, e.name, e.dim) as store:
        run_index([root], config, store, e, workers=1)
        old_id = store.get_file(str(text))["id"]
        binary_id = store.get_file(str(binary))["id"]
        store.set_note(old_id, "keep me")
        store.set_pin(old_id, True)
        store.commit()
        make(text, b"\x00new binary\x01" * 50)
        make(binary, b"now searchable text " * 30)
        fresh = make(root / "new.unknown", b"fresh searchable text " * 30)
        with patch.object(scanner, "_is_probably_text", wraps=scanner._is_probably_text) as sniff:
            stats = run_index([root], config, store, e, workers=1)
            assert stats.indexed == 3 and not stats.failed and sniff.call_count == 3
        assert store.get_file(str(text))["id"] == old_id
        assert store.get_file(str(text))["kind"] == "other" and store.file_text(old_id) == ""
        assert store.notes_for([old_id]) == {old_id: "keep me"} and old_id in store.pinned_ids()
        assert store.get_file(str(binary))["id"] == binary_id
        assert store.get_file(str(binary))["kind"] == "text" and "now searchable" in store.file_text(binary_id)
        assert store.get_file(str(fresh))["kind"] == "text"
        assert not store.bm25("old", 10) and store.bm25("searchable", 10)


def test_out_of_bounds_unknowns_still_sniff_and_preserve_prune_policy(tmp_path):
    root = tmp_path / "tree"
    root.mkdir()
    large = make(root / "large.unknown", b"large text " * 300)
    binary = make(root / "large.bin", b"\x00binary" * 400)
    tiny = make(root / "tiny.unknown", b"tiny")
    tiny_bin = make(root / "tiny.bin", b"\x00bin")
    regular = make(root / "README", b"regular text " * 10)
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False, max_file_bytes=1 << 20, min_file_bytes=1)
    e = HashingEmbedder()
    with Store(config.db_path, e.name, e.dim) as store:
        run_index([root], config, store, e, workers=1)
        assert store.get_file(str(large)) is not None and store.get_file(str(tiny)) is not None
        config.max_file_bytes = 1024
        config.min_file_bytes = 32
        with patch.object(scanner, "_is_probably_text", wraps=scanner._is_probably_text) as sniff:
            stats = run_index([root], config, store, e, workers=1, prune=True)
            assert stats.pruned == 2 and stats.skipped == 3 and sniff.call_count == 4
        assert store.get_file(str(large)) is None and store.get_file(str(tiny)) is None
        assert store.get_file(str(binary)) is not None and store.get_file(str(tiny_bin)) is not None
        assert store.get_file(str(regular)) is not None
        # Watcher/standalone callers do not receive advisory kinds.
        _, entries = scan_entries([root], config, [])
        kinds = {entry.path: entry.kind for entry in entries}
        assert kinds == {str(binary): "other", str(tiny_bin): "other", str(regular): "text"}
