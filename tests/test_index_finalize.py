from __future__ import annotations

import unittest
from unittest import mock

from core.index_finalize import backfill_symbols, finalize_index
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

    def test_symbol_backfill_only_opens_languages_with_definition_rules(self):
        from pathlib import Path

        store = mock.Mock()
        store.get_meta.return_value = None
        store.files_without_symbols.return_value = [
            {"id": 1, "path": "unused.CPP", "kind": "code"},
            {"id": 2, "path": "unused.html", "kind": "code"},
            {"id": 3, "path": "supported.PY", "kind": "code"},
            {"id": 4, "path": "missing.rs", "kind": "code"},
        ]
        store.replace_symbols.return_value = 1
        opened = []

        def read(path, **kwargs):
            opened.append(path.name)
            if path.name == "missing.rs":
                raise OSError("missing")
            self.assertEqual(kwargs, {"encoding": "utf-8", "errors": "ignore"})
            return "def example():\n    pass"

        with mock.patch.object(Path, "read_text", read):
            self.assertEqual(backfill_symbols(store, limit=17), 1)
        self.assertEqual(opened, ["supported.PY", "missing.rs"])
        store.files_without_symbols.assert_called_once_with(17)
        store.replace_symbols.assert_called_once_with(3, [("example", "function", 1, "def example():")])
        store.set_meta.assert_called_once_with("symbols_backfilled", "1")

    def test_symbol_backfill_all_unsupported_still_stamps_completion(self):
        from pathlib import Path

        store = mock.Mock()
        store.get_meta.return_value = None
        store.files_without_symbols.return_value = [{"id": 1, "path": "module.css", "kind": "code"}]
        with mock.patch.object(Path, "read_text", side_effect=AssertionError("unnecessary read")):
            self.assertEqual(backfill_symbols(store), 0)
        store.replace_symbols.assert_not_called()
        store.set_meta.assert_called_once_with("symbols_backfilled", "1")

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
