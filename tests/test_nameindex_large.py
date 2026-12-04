"""Large corpora must not build a 1.5 GB name index inside a query.

At 1M files the vectorised name index costs ~15 s and ~1.5 GB to build. That
is fine once, in the background of a long index run; it is not fine inside the
first keystroke. The SQL-backed scan answers the same query in ~170 ms, so a
large corpus without a ready sidecar takes that path instead.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import nameindex
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import run_index
from core.store import Store


class LargeCorpusTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        root = base / "corpus"
        root.mkdir()
        (root / "quarterly-budget.txt").write_text(
            "quarterly budget approved\n" * 4, encoding="utf-8"
        )
        self.config = IndexConfig(home=base / "home")
        self.config.home.mkdir(parents=True)
        embedder = HashingEmbedder()
        self.store = Store(base / "index.db", embedder.name, embedder.dim)
        self.addCleanup(self.store.close)
        run_index([root], self.config, self.store, embedder)

    def test_a_large_corpus_without_a_sidecar_uses_the_sql_scan(self):
        from core import search

        with mock.patch.object(nameindex, "sidecar_exists", return_value=False), \
                mock.patch.object(nameindex, "file_count", return_value=1_000_000), \
                mock.patch.object(nameindex, "search_rows", return_value=[(1, 9.0)]) as rows, \
                mock.patch.object(nameindex, "load") as load:
            result = search.fuzzy_files(self.store, "budget", 5, fast=True)
        self.assertEqual(result, [(1, 9.0)])
        rows.assert_called_once()
        load.assert_not_called()

    def test_a_small_corpus_still_vectorises(self):
        from core import search

        with mock.patch.object(nameindex, "sidecar_exists", return_value=False), \
                mock.patch.object(nameindex, "file_count", return_value=1_000), \
                mock.patch.object(nameindex, "search_rows") as rows:
            search.fuzzy_files(self.store, "budget", 5, fast=True)
        rows.assert_not_called()

    def test_a_ready_sidecar_is_used_even_on_a_large_corpus(self):
        from core import search

        with mock.patch.object(nameindex, "sidecar_exists", return_value=True), \
                mock.patch.object(nameindex, "file_count", return_value=1_000_000), \
                mock.patch.object(nameindex, "search_rows") as rows:
            search.fuzzy_files(self.store, "budget", 5, fast=True)
        rows.assert_not_called()

    def test_file_count_is_cached_on_the_store(self):
        first = nameindex.file_count(self.store)
        self.assertEqual(first, 1)
        # A closed connection makes any second query fail, so a cached answer
        # is the only way this can still return the count.
        self.store.conn.close()
        self.assertEqual(nameindex.file_count(self.store), first)


if __name__ == "__main__":
    unittest.main()
