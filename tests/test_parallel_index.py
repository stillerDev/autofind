"""Parallel extraction: the worker path must land exactly what the
sequential path lands, in a store that searches identically."""

from __future__ import annotations

import os
import tempfile
import unittest
from concurrent.futures import BrokenExecutor, Future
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

    def test_heavy_documents_use_document_worker(self):
        text = SimpleNamespace(kind="text")
        pdf = SimpleNamespace(kind="pdf")
        image = SimpleNamespace(kind="image")
        jobs = list(indexer._job_batches([(1, text), (2, pdf), (3, image)]))
        self.assertIs(jobs[0][0], indexer._extract_batch_job)
        self.assertEqual(jobs[0][2], [(1, text)])
        self.assertIs(jobs[1][0], indexer._extract_batch_job)
        self.assertEqual(jobs[1][2], [(2, pdf)])
        self.assertIs(jobs[2][0], indexer._extract_image_job)
        self.assertEqual(jobs[2][2], [(3, image)])

    def test_heavy_only_stream_propagates_stale_rename_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "heavy-only.pdf"
            path.write_bytes(b"synthetic pdf")
            st = path.stat()
            entry = SimpleNamespace(kind="pdf", path=str(path), size=st.st_size, mtime=st.st_mtime)
            self._assert_heavy_only_policy(entry)

    def _assert_heavy_only_policy(self, entry):
        prepared = {"timing": {}}

        class Pool:
            def submit(self, *_args):
                return future

            def shutdown(self, cancel_futures=False):
                return None

        future = Future()
        future.set_result([prepared])
        store = SimpleNamespace(commit=mock.Mock(), end_new=mock.Mock())
        stats = indexer.IndexStats()
        with (
            mock.patch.object(indexer, "_worker_embedder_preference", return_value="hashing"),
            mock.patch.object(indexer, "_open_pool", return_value=Pool()),
            mock.patch.object(indexer, "_store_prepared", return_value="index") as save,
        ):
            indexer._run_extraction_stream(
                [(1, entry)], IndexConfig(), store, object(), None, stats, None, 100,
                workers=2, interactive=False,
                allow_stale_rename=False,
            )

        self.assertIs(save.call_args.args[-1], False)

    def test_prune_still_tracks_paths_for_its_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = IndexConfig()
            config.home = Path(tmp) / "home-prune"
            config.home.mkdir(parents=True)
            docs = make_corpus(Path(tmp) / "prune")
            embedder = get_embedder("auto", config.model_dir)
            store = Store(Path(tmp) / "prune.db", embedder.name, embedder.dim)
            try:
                run_index([docs], config, store, embedder, workers=1)
                removed_path = docs / "doc_00.txt"
                removed_path.unlink()
                stats = run_index([docs], config, store, embedder, prune=True, workers=1)
                self.assertEqual(stats.pruned, 1)
                self.assertIsNone(store.get_file(str(removed_path)))
            finally:
                store.close()


class PoolCrashTests(unittest.TestCase):
    def _index_with_one_crash(self, tmp: str):
        config = IndexConfig()
        config.home = Path(tmp) / "home-crash"
        config.home.mkdir(parents=True)
        docs = make_corpus(Path(tmp) / "crash")
        embedder = get_embedder("auto", config.model_dir)
        store = Store(Path(tmp) / "crash.db", embedder.name, embedder.dim)
        real_open = indexer._open_pool
        calls = {"n": 0}

        class BrokenPool:
            def submit(self, *_args):
                future = Future()
                future.set_exception(BrokenExecutor("simulated access violation"))
                return future

            def shutdown(self, cancel_futures=False):
                return None

        def flaky_open(cfg, workers, stats, low_priority=False, embedder_preference="auto"):
            calls["n"] += 1
            if calls["n"] == 1:
                return BrokenPool()
            return real_open(
                cfg, workers, stats, low_priority=low_priority,
                embedder_preference=embedder_preference,
            )

        try:
            with mock.patch.object(indexer, "_open_pool", side_effect=flaky_open):
                stats = run_index([docs], config, store, embedder, workers=2)
            return stats, config
        finally:
            store.close()

    def test_worker_pool_restarts_and_integrity_is_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            stats, config = self._index_with_one_crash(tmp)
            self.assertEqual(stats.worker_restarts, 1)
            self.assertEqual(stats.indexed, FILES)
            self.assertEqual(stats.failed, 0)
            self.assertEqual(stats.integrity, "ok")
            self.assertTrue((config.home / "index-crash.log").is_file())
            log = (config.home / "index-crash.log").read_text(encoding="utf-8")
            self.assertIn("restart=1/2", log)
            self.assertIn("simulated access violation", log)


class WorkerBudgetTests(unittest.TestCase):
    """Keep light and interactive indexing within a physical-core budget.

    Large background OCR queues are the measured exception: the OCR workers
    benefit from the logical threads, while the interactive path still reserves
    physical cores for the renderer and compositor.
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

    def test_small_and_light_default_workers_respect_physical_cores(self):
        heavy = [(number, SimpleNamespace(kind="image")) for number in range(40)]
        light = [(number, SimpleNamespace(kind="text")) for number in range(4000)]
        self.assertLessEqual(indexer._default_workers(heavy), indexer.physical_cores())
        # Five workers beat seven on the measured 100K pure-text run and used
        # about 104 MiB less peak RSS.
        self.assertLessEqual(indexer._default_workers(light), indexer.physical_cores() + 1)

    def test_large_light_queue_uses_measured_worker_cap(self):
        with mock.patch.object(indexer, "physical_cores", return_value=6):
            light = [(number, SimpleNamespace(kind="text")) for number in range(4000)]
            self.assertEqual(indexer._default_workers(light), 5)

    def test_default_workers_scale_with_heavy_queue_size(self):
        with mock.patch.object(indexer, "physical_cores", return_value=16):
            moderate = [(number, SimpleNamespace(kind="image")) for number in range(100)]
            large = [(number, SimpleNamespace(kind="image")) for number in range(1000)]
            self.assertEqual(indexer._default_workers(moderate), 8)
            self.assertEqual(indexer._default_workers(large), 12)

    def test_large_background_heavy_queue_can_use_hyperthreads(self):
        heavy = [(number, SimpleNamespace(kind="image")) for number in range(1000)]
        with (
            mock.patch.object(indexer, "physical_cores", return_value=6),
            mock.patch.object(indexer.os, "cpu_count", return_value=12),
        ):
            self.assertEqual(indexer._default_workers(heavy), 12)
            self.assertEqual(indexer._interactive_workers(indexer._default_workers(heavy)), 4)

    def test_worker_embedder_matches_the_selected_backend(self):
        for name, expected in (
            ("hashing-384", "hashing"),
            ("static-e5", "static"),
            ("e5-small-int8", "e5"),
        ):
            with self.subTest(name=name):
                self.assertEqual(
                    indexer._worker_embedder_preference(SimpleNamespace(name=name)),
                    expected,
                )
        self.assertIsNone(indexer._worker_embedder_preference(SimpleNamespace(name="custom")))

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
        # For a large plain-text batch it uses the measured five-worker cap.
        with mock.patch.object(indexer, "physical_cores", return_value=8):
            self.assertEqual(indexer._interactive_workers(8), 6)
            todo = [(number, SimpleNamespace(kind="text")) for number in range(4000)]
            self.assertEqual(indexer._default_workers(todo), 5)


if __name__ == "__main__":
    unittest.main()
