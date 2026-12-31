from __future__ import annotations

import unittest
from unittest import mock

from core.index_finalize import finalize_index
from core.index_stats import IndexStats


class IndexFinalizeTests(unittest.TestCase):
    def test_prune_backfills_commits_and_integrity_keep_their_order(self):
        events = []
        store = mock.Mock()
        store.sealed = False
        store.prune.side_effect = lambda seen, roots: events.append("prune") or 2
        store.commit.side_effect = lambda: events.append("commit")
        stats = IndexStats(scanned=5, worker_restarts=1)
        seen = {"a.txt"}
        roots = ["docs"]
        progress = mock.Mock(side_effect=lambda *args: events.append("progress"))

        def record(name, result=0):
            return lambda store: events.append(name) or result

        with (
            mock.patch("core.index_finalize.backfill_phash", side_effect=record("phash", 3)),
            mock.patch("core.index_finalize.backfill_symbols", side_effect=record("symbols", 4)),
            mock.patch("core.index_finalize.backfill_doc_dates", side_effect=record("dates", 5)),
            mock.patch(
                "core.index_finalize.verify_index_integrity",
                side_effect=lambda store, stats: events.append("integrity"),
            ),
        ):
            finalize_index(store, stats, True, seen, roots, progress)

        self.assertEqual(
            events,
            ["progress", "prune", "commit", "phash", "symbols", "dates", "commit", "integrity"],
        )
        store.prune.assert_called_once_with(seen, roots)
        self.assertEqual((stats.pruned, stats.rehashed, stats.symbols, stats.doc_dates), (2, 3, 4, 5))
        self.assertIn("finalize", stats.timings)

    def test_sealed_sidecar_failure_is_recorded_and_does_not_abort_finalize(self):
        store = mock.Mock()
        store.sealed = True
        store.reseal_bm25.side_effect = OSError("reader is active")
        stats = IndexStats()

        with (
            mock.patch("core.index_finalize.backfill_phash", return_value=0),
            mock.patch("core.index_finalize.backfill_symbols", return_value=0),
            mock.patch("core.index_finalize.backfill_doc_dates", return_value=0),
        ):
            finalize_index(store, stats, False, None, [])

        self.assertEqual(stats.errors, [("bm25seal", "OSError: reader is active")])
        store.commit.assert_has_calls([mock.call(), mock.call()])


if __name__ == "__main__":
    unittest.main()
