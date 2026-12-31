"""Regressions for destructive/stale indexing and watcher edge cases."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from core.config import IndexConfig, save_index_rules
from core.embed import HashingEmbedder
from core.index_extract import _extract_image_job, _extract_text_job
from core.index_image_dedupe import same_pixels
from core.index_persist import store_prepared
from core.index_stats import IndexStats
from core.indexer import index_single, run_index
from core.indexing_service import start_index
from core.scanner import FileEntry, iter_entries, kind_for
from core.store import Store
from core.watch import Watcher


class IndexSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.docs = self.root / "docs"
        self.docs.mkdir()
        self.config = IndexConfig(home=self.root / "home", ocr_enabled=False)
        self.embedder = HashingEmbedder()
        self.store = Store(self.config.db_path, self.embedder.name, self.embedder.dim)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def index(self, **kwargs):
        return run_index([self.docs], self.config, self.store, self.embedder, workers=1, **kwargs)

    def write(self, name, text):
        path = self.docs / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_explicit_reindex_keeps_notes_pins_tags_and_file_id(self):
        path = self.write("old.txt", "old content " * 20)
        self.index()
        ident = self.store.get_file(str(path))["id"]
        self.store.set_note(ident, "keep this note")
        self.store.set_pin(ident, True)
        self.store.set_tag(ident, "project")
        self.store.commit()
        path.write_text("new content " * 25, encoding="utf-8")
        self.assertGreater(index_single(self.store, self.embedder, path, self.config), 0)
        self.assertEqual(self.store.get_file(str(path))["id"], ident)
        self.assertEqual(self.store.notes_for([ident]), {ident: "keep this note"})
        self.assertIn(ident, self.store.pinned_ids())
        self.assertIn("project", self.store.tags_for([ident])[ident])
        self.assertIn("new content", self.store.file_text(ident))
        # Explicit refresh must also clear content of tiny/empty files.
        path.write_text("", encoding="utf-8")
        self.assertEqual(index_single(self.store, self.embedder, path, self.config), 0)
        self.assertEqual(self.store.file_text(ident), "")
        self.assertIn(ident, self.store.pinned_ids())

    def test_empty_changed_file_clears_old_chunks_symbols_and_date(self):
        path = self.write("source.py", "# 2024-01-03\ndef obsolete():\n    return 'old searchable secret'\n")
        self.index()
        ident = self.store.get_file(str(path))["id"]
        self.assertTrue(self.store.find_symbols("obsolete"))
        self.store.set_doc_date(ident, "2024-01-03")
        path.write_text(" " * 99, encoding="utf-8")
        self.index()
        self.assertEqual(self.store.file_text(ident), "")
        self.assertFalse(self.store.find_symbols("obsolete"))
        self.assertIsNone(self.store.get_file(str(path))["doc_date"])
        self.assertEqual(self.index().skipped, 1)

    def test_worker_replaces_empty_symbol_set(self):
        path = self.write("source.py", "def obsolete():\n    return 'old searchable secret'\n")
        self.index()
        ident = self.store.get_file(str(path))["id"]
        self.assertTrue(self.store.find_symbols("obsolete"))
        path.write_text("# no functions left in this source file\n" * 4, encoding="utf-8")
        entry = FileEntry(str(path), path.stat().st_size, path.stat().st_mtime, "code")
        with mock.patch("core.index_extract._worker_embedder", return_value=self.embedder):
            payload = _extract_text_job(entry, self.config)
        self.assertEqual(payload["symbols"], [])
        store_prepared(entry, payload, self.store, IndexStats())
        self.assertFalse(self.store.find_symbols("obsolete"))
        self.assertIn("no functions", self.store.file_text(ident))

    def test_plain_text_size_policy_applies_to_sequential_index(self):
        self.config.content_skip_over_mb = 1
        path = self.write("large.txt", "secret not indexed " * 70000)
        self.index()
        row = self.store.get_file(str(path))
        self.assertIsNotNone(row)
        self.assertEqual(self.store.file_text(row["id"]), "")

    def test_prune_preserves_rows_if_root_is_offline(self):
        path = self.write("note.txt", "personal files " * 20)
        self.index()
        ident = self.store.get_file(str(path))["id"]
        self.store.set_note(ident, "keep")
        self.store.commit()
        self.docs.rename(self.root / "offline")
        stats = self.index(prune=True)
        self.assertEqual(stats.pruned, 0)
        self.assertTrue(any("prune skipped" in error for _, error in stats.errors))
        self.assertEqual(self.store.notes_for([ident]), {ident: "keep"})

    def test_img_duplicate_replacement_clears_old_payload_and_promotes_alias(self):
        first = self.docs / "original.png"
        second = self.docs / "different.png"
        Image.new("RGB", (40, 40), "red").save(first)
        Image.new("RGB", (40, 40), "blue").save(second)
        self.index()
        ident = self.store.get_file(str(second))["id"]
        self.assertIsNotNone(self.store.image_by_file_id(ident))
        second.write_bytes(first.read_bytes())
        self.index()
        self.assertIsNone(self.store.image_by_file_id(ident))
        self.assertEqual(self.store.get_file(str(second))["id"], ident)
        first.unlink()
        self.index(prune=True)
        self.assertIsNotNone(self.store.image_by_file_id(ident))

    def test_phash_does_not_skip_updated_same_path(self):
        path = self.docs / "screenshot.png"
        Image.new("RGB", (40, 40), "red").save(path)
        self.index()
        Image.new("RGB", (40, 40), "blue").save(path)
        stamp = path.stat()
        entry = FileEntry(str(path), stamp.st_size, stamp.st_mtime, "image")
        with mock.patch("core.index_extract._worker_visual", return_value=None):
            payload = _extract_image_job(entry, self.config)
        self.assertNotEqual(payload.get("status"), "same-content")
        self.assertTrue(payload["thumb"])

    def test_watcher_recent_edit_is_not_deletion(self):
        path = self.write("watch.txt", "initial " * 30)
        self.index()
        watcher = Watcher([self.docs], self.config, self.config.db_path, settle=0)
        previous = watcher._snapshot()
        path.write_text("updated " * 30, encoding="utf-8")
        watcher.settle = 120
        current = watcher._snapshot(previous)
        self.assertEqual(watcher._diff(previous, current), ([], []))

    def test_watcher_event_obeys_root_exclusions(self):
        path = self.write("private.txt", "private content " * 30)
        save_index_rules(self.config.home, {"roots": {str(self.docs): {"exclusions": ["private.txt"]}}})
        watcher = Watcher([self.docs], self.config, self.config.db_path, settle=0)
        watcher._apply(self.store, self.embedder, None, [str(path)], [])
        self.assertIsNone(self.store.get_file(str(path)))

    def test_multiple_roots_do_not_share_excluded_dirs(self):
        other = self.root / "other"
        other.mkdir()
        save_index_rules(self.config.home, {"roots": {str(self.docs): {"excluded_dirs": ["local-only"]}}})
        job = mock.Mock()
        outcome = start_index({"roots": [str(self.docs), str(other)]}, self.config, self.config.db_path, job)
        self.assertTrue(outcome["started"])
        supplied = job.start.call_args.args[1]
        self.assertNotIn("local-only", supplied.excluded_dirs)

    def test_utf16_unknown_extension_is_text_and_rgba_diff_is_not_equal(self):
        path = self.docs / "document.unknown"
        path.write_text("text " * 20, encoding="utf-16")
        self.assertEqual(kind_for(path), "text")
        first = self.docs / "first.png"
        second = self.docs / "second.png"
        Image.new("RGBA", (10, 10), (255, 0, 0, 255)).save(first)
        Image.new("RGBA", (10, 10), (0, 0, 255, 255)).save(second)
        self.assertFalse(same_pixels(str(first), str(second)))

    def test_name_only_binary_size_filter_parity(self):
        path = self.docs / "tiny.bin"
        path.write_bytes(b"\x00\x01")
        self.assertEqual(next(iter_entries([path], min_bytes=32)).path, str(path))
        self.assertEqual(next(iter_entries([self.docs], min_bytes=32)).path, str(path))

    def test_seal_encrypts_ocr_boxes_and_unseal_restores_them(self):
        from core import store as store_mod
        from core import vault
        path = self.docs / "shot.png"
        Image.new("RGB", (40, 40), "red").save(path)
        self.index()
        ident = self.store.get_file(str(path))["id"]
        secret_boxes = '[{"text":"unique secret OCR"}]'
        self.store.conn.execute("UPDATE images SET ocr_boxes=? WHERE file_id=?", (secret_boxes, ident))
        self.store.commit()
        previous_vault = vault.current()
        vault.install(vault.Vault(b"v" * 32))
        try:
            self.store.seal_index()
            row = self.store.image_by_file_id(ident)
            self.assertTrue(vault.Vault.is_sealed(row["ocr_boxes"]))
            self.assertNotIn(b"unique secret OCR", row["ocr_boxes"])
            self.store.unseal_index()
            self.assertEqual(self.store.image_by_file_id(ident)["ocr_boxes"], secret_boxes)
        finally:
            store_mod.clear_bm25_cache()
            vault.install(previous_vault)

    def test_evicted_async_bm25_builder_cannot_publish_plaintext(self):
        from core import store as store_mod
        self.write("search.txt", "searchable content " * 20)
        self.index()
        queued = []

        class DeferredThread:
            def __init__(self, *, target, **_kwargs):
                queued.append(target)

            def start(self):
                pass

        self.store._ram_bm25 = True
        with (
            mock.patch.object(store_mod, "_BM25", {"key": None, "index": None, "building_fp": None}),
            mock.patch.object(store_mod, "INRAM_BM25_MIN_CHUNKS", 0),
            mock.patch.object(store_mod.threading, "Thread", DeferredThread),
            mock.patch.object(store_mod.bm25mod.InRamBM25, "write_memmap_sidecar") as write,
        ):
            self.assertIsNone(self.store.inram_bm25())
            self.assertEqual(len(queued), 1)
            store_mod.clear_bm25_cache()
            queued[0]()
            write.assert_not_called()
            self.assertIsNone(store_mod._BM25["index"])

    def test_bm25_generation_changes_when_final_chunk_id_reused(self):
        path = self.write("old.txt", "old content " * 20)
        self.index()
        original = self.store._chunks_fingerprint()
        path.write_text("new content " * 20, encoding="utf-8")
        index_single(self.store, self.embedder, path, self.config)
        revised = self.store._chunks_fingerprint()
        self.assertEqual(original[:3], revised[:3], "SQLite reused the same chunk id")
        self.assertNotEqual(original, revised)
        self.assertNotEqual(self.store._bm25_sidecar_prefix(original), self.store._bm25_sidecar_prefix(revised))
