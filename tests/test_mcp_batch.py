"""Two more ways to cut agent round trips.

`batch` asks several fact questions in one call; `filter_results` narrows the
last search page by matching lines without a second search of the whole index.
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
from core.mcp import McpServer
from core.store import Store

PAD = "\n".join(f"# filler {number}" for number in range(30))


class BatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(cls.tmp.name)
        cls.root = base / "corpus"
        cls.root.mkdir()
        (cls.root / "alpha.txt").write_text(
            "migration budget approved 42000\n" + PAD, encoding="utf-8"
        )
        (cls.root / "beta.txt").write_text(
            "release checklist signed by owner\n" + PAD, encoding="utf-8"
        )
        cls.config = IndexConfig(home=base / "home")
        cls.config.home.mkdir(parents=True)
        embedder = HashingEmbedder()
        cls.db = base / "index.db"
        store = Store(cls.db, embedder.name, embedder.dim)
        run_index([cls.root], cls.config, store, embedder)
        store.close()
        cls.server = McpServer(cls.db, cls.config)

    @classmethod
    def tearDownClass(cls):
        cls.server.close()
        store_mod.clear_bm25_cache()
        cls.tmp.cleanup()

    def _call(self, name: str, arguments: dict) -> dict:
        response = self.server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        result = response["result"]
        return json.loads(result["content"][0]["text"])

    def test_batch_answers_several_questions_in_one_call(self):
        payload = self._call("batch", {
            "queries": ["migration budget approved", "release checklist signed"],
            "max_chars": 800,
        })
        self.assertEqual(len(payload["a"]), 2)
        self.assertTrue(all(row[0] for row in payload["a"]))

    def test_batch_shares_one_path_table_and_drops_answer_overhead(self):
        queries = ["migration budget approved", "release checklist signed"]
        payload = self._call("batch", {"queries": queries, "max_chars": 800})
        # Paths are paid once; each answer is a [text, file index, line] row.
        self.assertEqual(len(payload["files"]), 2)
        self.assertTrue(all(len(row) == 3 for row in payload["a"]))
        self.assertNotIn("confidence", json.dumps(payload))
        self.assertNotIn("source", json.dumps(payload))
        separate = [
            self._call("answer", {"query": query}) for query in queries
        ]
        batch_size = len(json.dumps(payload, ensure_ascii=False))
        separate_size = sum(len(json.dumps(item, ensure_ascii=False)) for item in separate)
        self.assertLess(batch_size, separate_size)
        # Measured with cl100k: two questions save ~30%, five save ~53%.
        # Anything under a quarter means the shared table stopped working.
        self.assertLess(batch_size, separate_size * 0.75)

    def test_batch_refuses_more_than_five_queries(self):
        payload = self._call("batch", {"queries": ["a"] * 6})
        self.assertIn("hint", payload)

    def test_filter_results_keeps_only_files_with_matching_lines(self):
        page = self._call("search", {"query": "budget", "page_size": 5})
        self.assertTrue(page["hits"])
        payload = self._call("filter_results", {"query": "signed"})
        self.assertLessEqual(len(payload["paths"]), len(page["hits"]))
        self.assertTrue(all("alpha.txt" not in path for path in payload["paths"]))

    def test_filter_results_without_a_previous_search_says_so(self):
        self.server._last_paths = []
        payload = self._call("filter_results", {"query": "signed"})
        self.assertIn("hint", payload)


if __name__ == "__main__":
    unittest.main()
