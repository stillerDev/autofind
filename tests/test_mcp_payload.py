"""What a tool result is allowed to cost.

An MCP result is billed to the model by the token, so the shape of a hit is a
budget decision, not a style one. This file pins the decisions:

  * a hit is {path, modified, snippet} — name, kind, size and score are all
    derivable from the path or from the order, and together they were ~17% of
    every response;
  * a snippet appears only when the query matched *inside* the file, because
    a file that matched by name has no match to show, and the file head is not
    an answer;
  * identical boilerplate is shown once and repeated hits carry `same_as`;
  * a page is five hits — five good ones beat ten mediocre ones, and the cursor
    costs 40 ms;
  * a snippet is one line of ~90 characters.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from core import store as store_mod
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import run_index
from core.mcp import DEFAULT_PAGE, SNIPPET_CHARS, McpServer
from core.store import Store


class PayloadBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(cls.tmp.name) / "corpus"
        root.mkdir()
        for index in range(8):
            (root / f"report_{index}.txt").write_text(
                "квартальный бюджет проекта на март, строка номер "
                f"{index}\n" + "наполнение " * 40,
                encoding="utf-8",
            )
            # Names only: nothing in the text says "scan".
            (root / f"scan_{index:04d}.txt").write_text(
                "совершенно другой текст без совпадений\n", encoding="utf-8")
        cls.config = IndexConfig(home=Path(cls.tmp.name) / "home")
        embedder = HashingEmbedder()
        cls.db = Path(cls.tmp.name) / "index.db"
        store = Store(cls.db, embedder.name, embedder.dim)
        run_index([root], cls.config, store, embedder)
        store.close()
        cls.server = McpServer(cls.db, cls.config)

    @classmethod
    def tearDownClass(cls):
        cls.server.close()
        for key in ("index", "key", "fp", "building_fp", "stale_fp"):
            store_mod._BM25[key] = None
        cls.tmp.cleanup()

    def _search(self, query: str, **arguments) -> dict:
        payload = self.server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search", "arguments": {"query": query, **arguments}},
        })["result"]["content"][0]["text"]
        return json.loads(payload)

    def test_a_content_hit_is_path_date_and_snippet(self):
        hits = self._search("бюджет")["hits"]
        self.assertTrue(hits)
        for hit in hits:
            self.assertLessEqual(set(hit), {"path", "modified", "snippet", "same_as"}, hit)
            self.assertIn("modified", hit)
            self.assertIn("path", hit)
            self.assertFalse("snippet" in hit and "same_as" in hit, hit)
        # Identical boilerplate is paid for once; the other hits point at it.
        self.assertTrue(any("snippet" in hit for hit in hits))
        for hit in hits:
            if "snippet" in hit:
                self.assertIn("бюджет", hit["snippet"].lower())

    def test_a_name_only_hit_carries_no_snippet(self):
        hits = self._search("scan_00")["hits"]
        self.assertTrue(hits, "the name index must still answer")
        for hit in hits:
            self.assertEqual(set(hit), {"path", "modified"}, hit)

    def test_the_default_page_is_five(self):
        payload = self._search("report")
        self.assertEqual(DEFAULT_PAGE, 5)
        self.assertLessEqual(len(payload["hits"]), 5)
        self.assertIsNotNone(payload["next_cursor"], "eight matches, five shown")
        second = self._search("report", cursor=payload["next_cursor"])
        self.assertTrue(second["hits"])

    def test_a_snippet_is_one_bounded_line(self):
        hits = self._search("бюджет")["hits"]
        for hit in hits:
            snippet = hit.get("snippet")
            if snippet is None:
                self.assertIn("same_as", hit)  # repeated boilerplate
                continue
            self.assertLessEqual(len(snippet), SNIPPET_CHARS + 1)  # the ellipsis
            self.assertNotIn("\n", snippet)


if __name__ == "__main__":
    unittest.main()
