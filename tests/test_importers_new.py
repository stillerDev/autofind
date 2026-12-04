"""DocFetcher and Agent Ransack switch-over tests.

Their formats are not stable enough to promise a full schema import. What we
can promise is roots, exclusions, saved queries and bookmarked files read from
the text they export, with the same best-effort policy as the other importers.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.embed import HashingEmbedder
from core.importers import MAX_CONFIG_BYTES, import_bookmarks, import_queries, read_rules
from core.store import Store

DOCFETCHER = """\
# DocFetcher properties export
root.folder=C:\\Users\\me\\Documents
index.excluded=C:\\Users\\me\\Documents\\cache
search.query=budget 2026
bookmark.0=C:\\Users\\me\\Documents\\report.pdf
favorite.1=C:\\Users\\me\\Documents\\plan.docx
"""

RANSACK = """\
<?xml version="1.0"?>
<searches>
  <search name="react" query="cannot find module react-dom" path="C:\\Users\\me\\code" />
</searches>
<favorites>
  <favorite path="C:\\Users\\me\\code\\notes.txt" label="notes" />
</favorites>
"""


class NewImporterTests(unittest.TestCase):
    def test_docfetcher_roots_exclusions_and_queries(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "docfetcher.properties"
            path.write_text(DOCFETCHER, encoding="utf-8")
            rules = read_rules("docfetcher", path)
            self.assertEqual(rules.source, "docfetcher")
            self.assertIn("C:\\Users\\me\\Documents", rules.roots)
            self.assertTrue(any("cache" in item for item in rules.exclusions))
            self.assertIn("budget 2026", rules.queries)
            self.assertIn("C:\\Users\\me\\Documents\\report.pdf", rules.bookmarks)
            self.assertIn("C:\\Users\\me\\Documents\\plan.docx", rules.bookmarks)

    def test_agent_ransack_queries_and_roots(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "ransack.xml"
            path.write_text(RANSACK, encoding="utf-8")
            rules = read_rules("agentransack", path)
            self.assertEqual(rules.source, "agentransack")
            self.assertIn("cannot find module react-dom", rules.queries)
            self.assertTrue(any("code" in root for root in rules.roots))
            self.assertIn("C:\\Users\\me\\code\\notes.txt", rules.bookmarks)

    def test_imported_bookmarks_pin_only_indexed_files(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp) / "corpus"
            root.mkdir()
            target = root / "report.txt"
            # Must clear IndexConfig.min_file_bytes (32) or the scanner drops
            # the fixture before it ever reaches the index.
            target.write_text("quarterly budget approved\n" * 4, encoding="utf-8")
            embedder = HashingEmbedder()
            store = Store(Path(tmp) / "index.db", embedder.name, embedder.dim)
            try:
                from core.config import IndexConfig
                from core.indexer import run_index
                run_index([root], IndexConfig(home=Path(tmp) / "home"), store, embedder)
                added = import_bookmarks(store, [str(target), str(root / "absent.txt")])
                self.assertEqual(added, 1)
                row = store.get_file(str(target))
                self.assertIsNotNone(row)
                self.assertIn(int(row["id"]), store.pinned_ids())
            finally:
                store.close()

    def test_imported_queries_reach_the_personal_layer(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            embedder = HashingEmbedder()
            store = Store(Path(tmp) / "index.db", embedder.name, embedder.dim)
            try:
                self.assertEqual(import_queries(store, ["budget 2026", "budget 2026"]), 2)
                # The personal layer dedupes identical queries itself.
                self.assertEqual(len(store.saved_searches()), 1)
            finally:
                store.close()

    def test_oversized_config_is_ignored(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "huge.properties"
            path.write_text(
                "search.query=budget\n" + "x" * (MAX_CONFIG_BYTES + 1), encoding="utf-8"
            )
            rules = read_rules("docfetcher", path)
            self.assertEqual(rules.queries, [])
            self.assertEqual(rules.roots, [])


if __name__ == "__main__":
    unittest.main()
