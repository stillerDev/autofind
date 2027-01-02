"""Regression tests for the hardening fixes.

Each test pins one failure that was real: a blocked regex query, a CSV formula
injection, a tied-timestamp trim, a bracketed IPv6 Host header, and the
explicit fuzzy-search backend selection.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

import numpy as np

from core import api
from core import store as store_mod
from core.nameindex import NameIndex
from core.search import finalize_score, fuzzy_files
from core.search_candidates import name_candidates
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
        with patch.dict(name_candidates.__globals__, {"sys": fake_sys}), \
             patch("core.search_candidates.nameindex.load") as load, \
             patch("core.search_candidates.nameindex.search_rows") as rows:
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
    def test_boot_preparation_starts_the_build_without_blocking(self):
        # A sealed index has no FTS table to fall back on, so the boot warm-up
        # exists to have the content index ready before the first keystroke.
        # It must start the build and return: holding the boot thread for the
        # ~85 s a 763k-chunk tokenization takes kept the UI on "warming up".
        import threading

        started = threading.Event()
        release = threading.Event()

        def slow_build(_texts):
            started.set()
            release.wait(10)
            index = Mock()
            index.fingerprint = None
            return index

        cache = {"key": None, "index": None, "building_fp": None, "fp": None}
        store = Store.__new__(Store)
        store.path = Path("C:\\tmp\\index.db")
        store._ram_bm25 = True
        store._content_revision = Mock(return_value="revision")
        store.conn = Mock()
        began = time.perf_counter()
        try:
            with patch.object(Store, "sealed", new_callable=PropertyMock, return_value=True), \
                    patch.object(store, "_stamps", return_value=(1, 2, 3, 4)), \
                    patch.object(store, "_chunks_fingerprint", return_value=(7, 9)), \
                    patch.object(store, "_load_sealed_bm25", return_value=None), \
                    patch.object(store, "_write_sealed_bm25"), \
                    patch.object(store_mod.sqlite3, "connect", return_value=Mock()), \
                    patch.object(store_mod, "_iter_chunk_texts", return_value=[]), \
                    patch.object(store_mod.bm25mod.InRamBM25, "build", side_effect=slow_build), \
                    patch.object(store_mod, "_BM25", cache):
                result = store.inram_bm25(wait=0)
                elapsed = time.perf_counter() - began
                self.assertIsNone(result, "boot does not wait for the build")
                self.assertLess(elapsed, 0.5, "boot blocked on the build")
                self.assertTrue(started.wait(3), "the build really started")
        finally:
            release.set()

    def test_query_does_not_wait_for_a_full_rebuild(self):
        # 763k chunks take ~85 s to tokenize. The sealed branch used to run
        # that on the request thread, so the first search after any index
        # change hung for over a minute (the probe timed out at 60 s). A
        # query must answer degraded instead, and the build continues.
        import threading

        started = threading.Event()
        release = threading.Event()

        def slow_build(_texts):
            started.set()
            release.wait(10)
            index = Mock()
            index.fingerprint = None
            return index

        cache = {"key": None, "index": None, "building_fp": None, "fp": None}
        store = Store.__new__(Store)
        store.path = Path("C:\\tmp\\index.db")
        store._ram_bm25 = True
        store._content_revision = Mock(return_value="revision")
        began = time.perf_counter()
        try:
            with patch.object(Store, "sealed", new_callable=PropertyMock, return_value=True), \
                    patch.object(store, "_stamps", return_value=(1, 2, 3, 4)), \
                    patch.object(store, "_chunks_fingerprint", return_value=(7, 9)), \
                    patch.object(store, "_load_sealed_bm25", return_value=None), \
                    patch.object(store, "_write_sealed_bm25"), \
                    patch.object(store_mod.sqlite3, "connect", return_value=Mock()), \
                    patch.object(store_mod, "_iter_chunk_texts", return_value=[]), \
                    patch.object(store_mod.bm25mod.InRamBM25, "build", side_effect=slow_build), \
                    patch.object(store_mod, "_BM25", cache), \
                    patch.object(store_mod, "BM25_QUERY_WAIT_S", 0.2):
                result = store.inram_bm25()
                elapsed = time.perf_counter() - began
                self.assertIsNone(result, "a query answers degraded, not blocked")
                self.assertLess(elapsed, 3.0, "the request thread waited for the build")
                self.assertTrue(started.wait(3), "the build really started")
        finally:
            release.set()

    def test_one_build_per_corpus_not_one_per_query(self):
        # The in-flight guard was keyed on `key`, which carries the file
        # stamps - and every search writes a recent-searches row, so every
        # query saw a new key, decided nothing was building, and started
        # another full 85 s rebuild. On the real sealed index that pinned
        # every core and starved the request threads.
        import threading

        started = threading.Event()
        release = threading.Event()
        builds = []

        def slow_build(_texts):
            builds.append(1)
            started.set()
            release.wait(10)
            index = Mock()
            index.fingerprint = None
            return index

        cache = {"key": None, "index": None, "building_fp": None, "fp": None}
        store = Store.__new__(Store)
        store.path = Path("C:\\tmp\\index.db")
        store._ram_bm25 = True
        store._content_revision = Mock(return_value="revision")
        store.conn = Mock()
        stamps = [(1, 2, 3, 4), (1, 2, 3, 5), (1, 2, 3, 6), (1, 2, 3, 7)]
        try:
            with patch.object(Store, "sealed", new_callable=PropertyMock, return_value=True), \
                    patch.object(store, "_stamps", side_effect=stamps), \
                    patch.object(store, "_chunks_fingerprint", return_value=(7, 9)), \
                    patch.object(store, "_load_sealed_bm25", return_value=None), \
                    patch.object(store, "_write_sealed_bm25"), \
                    patch.object(store_mod.sqlite3, "connect", return_value=Mock()), \
                    patch.object(store_mod, "_iter_chunk_texts", return_value=[]), \
                    patch.object(store_mod.bm25mod.InRamBM25, "build", side_effect=slow_build), \
                    patch.object(store_mod, "_BM25", cache), \
                    patch.object(store_mod, "BM25_QUERY_WAIT_S", 0.05):
                for _ in range(4):
                    store.inram_bm25()
                self.assertTrue(started.wait(3))
                time.sleep(0.3)
                self.assertEqual(len(builds), 1, "four queries started four rebuilds")
        finally:
            release.set()

    def test_a_write_does_not_reopen_the_sidecar(self):
        # `key` carries the file stamps, so any commit - a reclassify pass, a
        # recent-searches row - missed the fast path and decrypted the sealed
        # header again (~320 ms). The fingerprint is what decides whether the
        # installed index still describes this corpus.
        index = Mock()
        cache = {"key": ("old", 1, 2, 3, 4), "index": index,
                 "building_fp": (7, 9), "fp": (7, 9)}
        store = Store.__new__(Store)
        store.path = Path("C:////tmp////index.db")
        cache["key"] = (str(store.path), 1, 2, 3, 4, "revision")
        store._ram_bm25 = True
        store._content_revision = Mock(return_value="revision")
        with patch.object(Store, "sealed", new_callable=PropertyMock, return_value=True), \
                patch.object(store, "_stamps", return_value=(9, 9, 9, 9)), \
                patch.object(store, "_chunks_fingerprint", return_value=(7, 9)), \
                patch.object(store, "_load_sealed_bm25") as load, \
                patch.object(store_mod, "_BM25", cache):
            result = store.inram_bm25()
        self.assertIs(result, index)
        load.assert_not_called()
        self.assertEqual(cache["key"], (str(store.path), 9, 9, 9, 9, "revision"))

    def test_a_later_query_gets_the_finished_index(self):
        # The degraded answer is not permanent: once the background build
        # installs the index, the next query uses it without rebuilding.
        index = Mock()
        index.fingerprint = None
        cache = {"key": None, "index": None, "building_fp": None, "fp": None}
        store = Store.__new__(Store)
        store.path = Path("C:\\tmp\\index.db")
        store._ram_bm25 = True
        store._content_revision = Mock(return_value="revision")
        with patch.object(Store, "sealed", new_callable=PropertyMock, return_value=True), \
                patch.object(store, "_stamps", return_value=(1, 2, 3, 4)), \
                patch.object(store, "_chunks_fingerprint", return_value=(7, 9)), \
                patch.object(store, "_load_sealed_bm25", return_value=None), \
                patch.object(store, "_write_sealed_bm25"), \
                patch.object(store_mod.sqlite3, "connect", return_value=Mock()), \
                patch.object(store_mod, "_iter_chunk_texts", return_value=[]), \
                patch.object(store_mod.bm25mod.InRamBM25, "build", return_value=index), \
                patch.object(store_mod, "_BM25", cache), \
                patch.object(store_mod, "BM25_QUERY_WAIT_S", 0.05):
            store.inram_bm25()
            for _ in range(200):
                if cache.get("index") is not None:
                    break
                time.sleep(0.01)
            self.assertIs(cache.get("index"), index, "the background build installed it")
            cache["key"] = None  # pretend the stamps moved on a commit
            self.assertIs(store.inram_bm25(), index, "served from the installed index")


class SidecarFingerprintTests(unittest.TestCase):
    def test_a_readonly_store_still_records_the_sidecar_fingerprint(self):
        # The server opens readers only. `_remember_sealed_fp` swallowed the
        # read-only error, so a sidecar the server had just rebuilt was still
        # considered stale by the next index run - which then re-tokenized
        # the whole corpus for 85 s to rewrite an identical file.
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "index.db"
            Store(db, "hashing-384", 384, readonly=False).close()
            reader = Store(db, "hashing-384", 384, readonly=True)
            try:
                reader._remember_sealed_fp((11, 22))
                self.assertFalse(reader.conn.in_transaction, "receipt must not pin the read pool snapshot")
            finally:
                reader.close()
            check = Store(db, "hashing-384", 384, readonly=True)
            try:
                self.assertEqual(store_mod._meta(check.conn, "bm25_sealed_fp"), "[11, 22]")
            finally:
                check.close()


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
        common = {"base": 0.1, "mtime": 1_700_000_000.0, "now": 1_700_000_000.0}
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


class ServerBootOrderTests(unittest.TestCase):
    def test_nothing_heavy_runs_before_the_port_is_open(self):
        # serve() reclassified every extension on 52k files before binding
        # the socket: boot measured 14.1 s to /api/ready, of which the actual
        # warm-up was 0.4 s. The window cannot open until the port is up, so
        # the migration belongs behind it.
        with patch("core.applock.try_acquire", return_value=object()), \
                patch("core.applock.release"), \
                patch.object(api.vault_mod, "try_autoload"), \
                patch.object(api, "start_server", side_effect=RuntimeError("bound")), \
                patch("core.store.reclassify_kinds") as reclassify, \
                self.assertRaises(RuntimeError):
            api.serve(Path("C:\\tmp\\index.db"), SimpleNamespace(home=Path("C:\\tmp")))
        reclassify.assert_not_called()

    def test_the_reclassify_migration_still_runs(self):
        # Deferring it must not drop it: an index built before a new extractor
        # existed would keep the old kind until the next manual re-index.
        with patch("core.store.reclassify_kinds", return_value=3) as reclassify:
            api._reclassify_kinds_quietly(Path("C:\\tmp\\index.db"))
        reclassify.assert_called_once()


if __name__ == "__main__":
    unittest.main()
