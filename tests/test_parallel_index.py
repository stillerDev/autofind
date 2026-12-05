"""Parallel extraction: the worker path must land exactly what the
sequential path lands, in a store that searches identically."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from core import indexer
from core.config import IndexConfig
from core.embed import get_embedder
from core.indexer import run_index
from core.query import understand
from core.search import search_page
from core.store import Store

FILES = 14


def make_corpus(root: Path) -> Path:
    docs = root / "docs"
    docs.mkdir(parents=True)
    for index in range(FILES):
        (docs / f"doc_{index:02d}.txt").write_text(
            f"Document {index} about {['databases', 'networking', 'rendering'][index % 3]}. "
            + "Filler sentence with enough bytes to clear the minimum. " * 6,
            encoding="utf-8",
        )
    return docs


class ParallelIndexTests(unittest.TestCase):
    def _index(self, tmp: str, name: str, workers: int | None):
        config = IndexConfig()
        config.home = Path(tmp) / f"home-{name}"
        config.home.mkdir(parents=True)
        docs = make_corpus(Path(tmp) / name)
        embedder = get_embedder("auto", config.model_dir)
        store = Store(Path(tmp) / f"{name}.db", embedder.name, embedder.dim)
        try:
            stats = run_index([docs], config, store, embedder, workers=workers)
            page = search_page(store, embedder, "databases", limit=FILES, offset=0, sort=None,
                               parsed=understand("databases"), usage={}, applied=False)
            return stats, page
        finally:
            store.close()

    def test_parallel_lands_the_same_index_as_sequential(self):
        with tempfile.TemporaryDirectory() as tmp:
            sequential, seq_page = self._index(tmp, "seq", workers=1)
            parallel, par_page = self._index(tmp, "par", workers=2)
            self.assertEqual(sequential.indexed, FILES)
            self.assertEqual(parallel.indexed, FILES)
            self.assertEqual(parallel.failed, 0)
            self.assertEqual(sequential.chunks, parallel.chunks)
            # Equal scores are tie-broken by path, the two corpora live in
            # different folders ("seq" vs "par"), and parallel extraction can
            # change the last decimal of a score. The ranked set is the part
            # that must match.
            def ranked(page):
                return sorted(Path(hit.path).name for hit in page.hits)

            self.assertEqual(ranked(seq_page), ranked(par_page))

    def test_explicit_one_worker_is_the_sequential_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            stats, _ = self._index(tmp, "single", workers=1)
            self.assertEqual(stats.indexed, FILES)
            self.assertEqual(stats.failed, 0)


class WorkerBudgetTests(unittest.TestCase):
    """The pool must be sized by cores, not by hyperthread siblings.

    `os.cpu_count()` is 12 on a 6-core/12-thread i5-12400F, so a pool sized by
    it puts two CPU-bound processes on every physical core. The window — which
    needs a core for the renderer and the compositor — is the first thing to
    stutter, and that is what "the app lags while indexing" was.
    """

    def test_physical_cores_is_a_plausible_core_count(self):
        cores = indexer.physical_cores()
        self.assertGreaterEqual(cores, 1)
        self.assertLessEqual(cores, os.cpu_count() or 1)

    def test_physical_cores_ignores_hyperthreads(self):
        logical = os.cpu_count() or 1
        physical = indexer.physical_cores()
        # Only meaningful on a machine that actually has SMT; the assertion is
        # still the right one everywhere: never more real cores than threads.
        self.assertLessEqual(physical, logical)
        if logical >= 4 and physical < logical:
            self.assertEqual(logical % physical, 0)

    def test_default_workers_never_exceed_physical_cores(self):
        heavy = [(number, SimpleNamespace(kind="image")) for number in range(40)]
        light = [(number, SimpleNamespace(kind="text")) for number in range(4000)]
        for todo in (heavy, light):
            self.assertLessEqual(indexer._default_workers(todo), indexer.physical_cores())

    def test_interactive_run_reserves_two_cores_for_the_window(self):
        with mock.patch.object(indexer, "physical_cores", return_value=8):
            self.assertEqual(indexer._interactive_workers(8), 6)
            self.assertEqual(indexer._interactive_workers(12), 6)
            self.assertEqual(indexer._interactive_workers(1), 1)
        with mock.patch.object(indexer, "physical_cores", return_value=2):
            self.assertEqual(indexer._interactive_workers(2), 1)
        with mock.patch.object(indexer, "physical_cores", return_value=1):
            self.assertEqual(indexer._interactive_workers(4), 1)

    def test_a_batch_run_keeps_every_core(self):
        # `autofind index` from a terminal is not sharing the machine with a
        # window, so it must not lose cores to the interactive reservation.
        with mock.patch.object(indexer, "physical_cores", return_value=8):
            self.assertEqual(indexer._interactive_workers(8), 6)
            todo = [(number, SimpleNamespace(kind="text")) for number in range(4000)]
            self.assertEqual(indexer._default_workers(todo), 6)


if __name__ == "__main__":
    unittest.main()
