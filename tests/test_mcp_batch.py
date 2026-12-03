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
        for key in ("index", "key", "fp", "building_fp", "stale_fp"):
            store_mod._BM25[key] = None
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
        self.assertEqual(len(payload["answers"]), 2)
        self.assertTrue(all(item.get("answer") for item in payload["answers"]))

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
