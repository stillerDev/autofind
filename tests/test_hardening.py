"""Regression tests for the hardening fixes.

Each test pins one failure that was real: a blocked regex query, a CSV formula
injection, a tied-timestamp trim, a bracketed IPv6 Host header, and the
explicit fuzzy-search backend selection.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

import numpy as np

from core import api, store as store_mod
from core.nameindex import NameIndex
from core.search import finalize_score, fuzzy_files
from core.store import Store


class RegexGuardTests(unittest.TestCase):
    def test_nested_quantifier_is_refused(self):
        self.assertTrue(store_mod._regex_is_unsafe(r"(a+)+$"))
        self.assertTrue(store_mod._regex_is_unsafe(r"(?:ab*)*"))
        self.assertTrue(store_mod._regex_is_unsafe("a{5000}"))
        self.assertTrue(store_mod._regex_is_unsafe("x" * store_mod.MAX_REGEX_PATTERN + "1"))

    def test_ordinary_pattern_is_accepted(self):
        self.assertFalse(store_mod._regex_is_unsafe(r"TODO|FIXME"))
        self.assertFalse(store_mod._regex_is_unsafe(r"\b\w{2,8}\b"))


class CsvCellTests(unittest.TestCase):
    def test_formula_markers_are_neutralised(self):
        for value in ("=1+1", "+cmd", "-sum", "@import", "\tcalc"):
            self.assertTrue(api._csv_cell(value).startswith("'"))
        self.assertEqual(api._csv_cell("отчёт.pdf"), "отчёт.pdf")


class HighlightEscapeTests(unittest.TestCase):
    def test_indexed_markup_cannot_become_html(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        root = Path(__file__).resolve().parent.parent
        result = subprocess.run(
            [node, str(root / "tests" / "test_xss.js")],
            cwd=root, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class HostHeaderTests(unittest.TestCase):
    def _ok(self, host: str, origin: str | None = None) -> bool:
        headers = {"Host": host}
        if origin:
            headers["Origin"] = origin
        return api.Handler._host_ok(SimpleNamespace(headers=headers))

    def test_ipv6_loopback_is_accepted(self):
        self.assertTrue(self._ok("[::1]:8765"))
        self.assertTrue(self._ok("127.0.0.1:8765"))

    def test_foreign_host_and_origin_are_rejected(self):
        self.assertFalse(self._ok("evil.example"))
        self.assertFalse(self._ok("127.0.0.1:8765", "https://evil.example"))


class RecentSearchTrimTests(unittest.TestCase):
    def test_tied_timestamps_still_keep_exactly_ten(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "index.db", "hashing-384", 384)
            try:
                with patch("core.store.time.time", return_value=1_700_000_000.0):
                    for index in range(12):
                        store.save_search_query(f"query {index}")
                store.commit()
                count = store.conn.execute("SELECT COUNT(*) FROM recent_searches").fetchone()[0]
                self.assertEqual(count, 10)
            finally:
                store.close()  # Windows must release index.db before the tmp dir goes


class FuzzyBackendTests(unittest.TestCase):
    def test_explicit_flag_overrides_import_order(self):
        calls: list[str] = []

        class FakeStore:
            pass

        # Patch the module's `sys` reference, not sys.modules itself: replacing
        # the real dict breaks imports inside unrelated code.
        fake_sys = SimpleNamespace(modules={"numpy": object()})
        with patch.dict(fuzzy_files.__globals__, {"sys": fake_sys}), \
             patch("core.search.nameindex.load") as load, \
             patch("core.search.nameindex.search_rows") as rows:
            load.return_value.search.side_effect = lambda text, limit: calls.append("numpy") or []
            rows.side_effect = lambda store, text, limit: calls.append("sql") or []
            fuzzy_files(FakeStore(), "x", 5, fast=False)
            fuzzy_files(FakeStore(), "x", 5, fast=True)
        self.assertEqual(calls, ["sql", "numpy"])


class PinUiTests(unittest.TestCase):
    def test_unpin_repaints_idle_list(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        root = Path(__file__).resolve().parent.parent
        result = subprocess.run(
            [node, str(root / "tests" / "test_pin_ui.js")],
            cwd=root, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class SearchCacheEvictionTests(unittest.TestCase):
    def test_bytes_values_evict_without_unpacking(self):
        cache = {"a": b"x" * 30, "b": b"y" * 20}
        with patch.object(api, "SEARCH_CACHE_LIMIT", 2), \
                patch.object(api, "SEARCH_CACHE_MAX_BYTES", 25):
            api.prune_search_cache(cache)
        self.assertEqual(cache, {"b": b"y" * 20})

    def test_recent_query_survives_sixty_distinct_later_queries(self):
        # A burst of unique queries must not throw away the query the user is
        # still refining. The 48-entry cache evicted it after 48 probes and
        # turned a 0.43 ms repeat into a 391 ms cold search.
        cache = {"probe": b"x" * 200}
        for index in range(60):
            cache[f"unique-{index}"] = b"x" * 200
            api.prune_search_cache(cache)
        self.assertIn("probe", cache)
        self.assertLessEqual(len(cache), api.SEARCH_CACHE_LIMIT)
        self.assertLessEqual(sum(len(value) for value in cache.values()),
                             api.SEARCH_CACHE_MAX_BYTES)


class SealedBm25CompatibilityTests(unittest.TestCase):
    def test_pickled_legacy_sidecar_falls_back_instead_of_crashing(self):
        # numpy 2 refuses object arrays unless allow_pickle=True. Legacy sealed
        # sidecars can contain one; the server must rebuild from the index,
        # not answer HTTP 500 on every query.
        store = Store.__new__(Store)
        vault = Mock()
        vault.open_bytes.return_value = b"legacy-npz"
        with tempfile.TemporaryDirectory() as tmp:
            sidecar = Path(tmp) / "bm25.sealed"
            sidecar.write_bytes(b"ciphertext")
            with patch.object(Store, "_sealed_bm25_path", return_value=sidecar), \
                    patch.object(store_mod.vault_mod, "current", return_value=vault), \
                    patch.object(store_mod.vault_mod.Vault, "is_sealed", return_value=True), \
                    patch("numpy.load",
                          side_effect=ValueError("pickled object data")):
                self.assertIsNone(store._load_sealed_bm25((1, 1)))


class SealedBm25RebuildTests(unittest.TestCase):
    def test_failed_sealed_sidecar_rebuilds_synchronously(self):
        # A sealed index has no FTS table to fall back on. Returning None here
        # made every query raise `no such table: chunks_fts` while the daemon
        # thread rebuilt; the foreground request must get the rebuilt index.
        from unittest.mock import MagicMock

        store = Store.__new__(Store)
        store.path = Path("C:\\tmp\\index.db")
        store._ram_bm25 = True
        index = Mock()
        index.fingerprint = None
        cache = {"key": None, "index": None, "building": None, "fp": None}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(Store, "sealed", new_callable=PropertyMock,
                             return_value=True), \
                patch.object(store, "_stamps", return_value=(1, 2, 3, 4)), \
                patch.object(store, "_chunks_fingerprint", return_value=(7, 9)), \
                patch.object(store, "_load_sealed_bm25", return_value=None), \
                patch.object(store, "_write_sealed_bm25") as write, \
                patch.object(store_mod.sqlite3, "connect",
                             return_value=MagicMock()), \
                patch.object(store_mod, "_iter_chunk_texts", return_value=[]), \
                patch.object(store_mod.bm25mod.InRamBM25, "build",
                             return_value=index), \
                patch.object(store_mod, "_BM25", cache):
            result = store.inram_bm25()
        self.assertIs(result, index)
        write.assert_called_once_with(index)


class StoreCacheBudgetTests(unittest.TestCase):
    def test_server_stores_keep_a_small_private_page_cache(self):
        # Five read Stores plus the write Store held ~14 MB of private page
        # cache before a single file was searched. The OS already caches the
        # mmap, so the private budget can be small.
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "index.db"
            write = Store(db, "hashing-384", 384, readonly=False)
            try:
                self.assertEqual(
                    int(write.conn.execute("PRAGMA cache_size").fetchone()[0]), -32000
                )
            finally:
                write.close()
            read = Store(db, "hashing-384", 384, readonly=True)
            try:
                self.assertEqual(
                    int(read.conn.execute("PRAGMA cache_size").fetchone()[0]), -512
                )
            finally:
                read.close()


class NameIndexMemoryTests(unittest.TestCase):
    def test_cyrillic_fallback_decodes_only_candidates(self):
        # Materialising every lowered name cost ~50-80 MiB at 1M files and
        # stayed resident for the life of the server. The Python fallback only
        # needs the capped candidate set.
        rows = [
            {"id": 1, "path": r"C:\docs\отчет.txt", "name": "отчет.txt",
             "char_mask": 0, "size": 10, "mtime": 1.0, "kind": "text"},
            {"id": 2, "path": r"C:\docs\notes.txt", "name": "notes.txt",
             "char_mask": 0, "size": 10, "mtime": 2.0, "kind": "text"},
        ]
        index = NameIndex.from_rows(rows)
        with patch.object(NameIndex, "_candidates", return_value=np.array([0])), \
                patch.object(NameIndex, "lowered", new_callable=PropertyMock,
                             side_effect=AssertionError("materialised all names")):
            hits = index.search("отт")
        self.assertEqual([file_id for file_id, _ in hits], [1])


class MultiWordNameTests(unittest.TestCase):
    """`browser extension` must find BROWSER_EXTENSION.md, not only `name:`."""

    @staticmethod
    def _row(file_id: int, name: str, folder: str = "chess-ai") -> dict:
        return {
            "id": file_id,
            "path": f"C:\\corpus\\{folder}\\{name}",
            "name": name,
            "char_mask": 0,
            "kind": "text",
            "size": 100,
            "mtime": 1_700_000_000.0 + file_id,
        }

    def test_name_index_matches_all_tokens_across_separators(self):
        rows = [
            self._row(1, "BROWSER_EXTENSION.md"),
            self._row(2, "browser-extension.txt"),
            self._row(3, "README.md"),
        ]
        index = NameIndex.from_rows(rows)
        found = [file_id for file_id, _ in index.search("browser extension", 5)]
        self.assertEqual(found[:2], [1, 2])

    def test_folder_token_counts_as_a_match(self):
        rows = [self._row(1, "summary.md", "chess-ai"), self._row(2, "summary.md", "other")]
        index = NameIndex.from_rows(rows)
        found = [file_id for file_id, _ in index.search("chess summary", 5)]
        self.assertEqual(found[0], 1)

    def test_finalize_score_boosts_all_token_matches(self):
        common = dict(base=0.1, mtime=1_700_000_000.0, now=1_700_000_000.0)
        exact = finalize_score(
            name="BROWSER_EXTENSION.md", path="C:\\corpus\\BROWSER_EXTENSION.md",
            text="browser extension", **common,
        )
        folder = finalize_score(
            name="summary.md", path="C:\\corpus\\chess-ai\\summary.md",
            text="chess summary", **common,
        )
        unrelated = finalize_score(
            name="notes.txt", path="C:\\corpus\\notes.txt",
            text="browser extension", **common,
        )
        self.assertGreater(exact, folder)
        self.assertGreater(folder, unrelated)


if __name__ == "__main__":
    unittest.main()
