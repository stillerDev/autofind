"""Reading tools: a definition, a window, a map — all bounded on purpose.

The point of these is the bill. An agent without them reads whole files and
lists whole trees; the tools exist so it can pay for a paragraph instead.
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

FILLER = "\n".join(f"    value_{index} = {index}  # filler line" for index in range(120))


class ReadToolsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.root = Path(cls.tmp.name) / "proj"
        (cls.root / "src").mkdir(parents=True)
        (cls.root / "docs").mkdir()
        (cls.root / "README.md").write_text(
            "# Project\n\nWhat it does.\n" + "README filler paragraph.\n" * 30,
            encoding="utf-8")
        (cls.root / "src" / "app.py").write_text(
            "def build_report(path, limit=10):\n"
            "    \"\"\"Build the quarterly report.\"\"\"\n"
            "    rows = []\n"
            "    return rows\n\n\n" + FILLER + "\n",
            encoding="utf-8",
        )
        (cls.root / "src" / "util.py").write_text(
            "def helper():\n    return 1\n" + "# helper filler\n" * 40,
            encoding="utf-8")
        (cls.root / "docs" / "notes.md").write_text("notes\n" * 50, encoding="utf-8")
        cls.config = IndexConfig(home=Path(cls.tmp.name) / "home")
        embedder = HashingEmbedder()
        cls.db = Path(cls.tmp.name) / "index.db"
        store = Store(cls.db, embedder.name, embedder.dim)
        run_index([cls.root], cls.config, store, embedder)
        # Close the writer before the server opens its own read-only handle:
        # an uncommitted index is invisible to a second connection.
        store.close()
        cls.server = McpServer(cls.db, cls.config)

    @classmethod
    def tearDownClass(cls):
        cls.server.close()
        for key in ("index", "key", "fp", "building_fp", "stale_fp"):
            store_mod._BM25[key] = None
        cls.tmp.cleanup()

    def _call(self, name: str, arguments: dict) -> dict:
        text = self.server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })["result"]["content"][0]["text"]
        return json.loads(text)

    def test_read_symbol_returns_the_body_not_the_file(self):
        payload = self._call("read_symbol", {"name": "build_report"})
        self.assertIn("def build_report", payload["text"])
        self.assertIn("return rows", payload["text"])
        self.assertEqual(payload["kind"], "function")
        self.assertLessEqual(len(payload["text"]), 1200)
        whole_file = (self.root / "src" / "app.py").read_text(encoding="utf-8")
        self.assertLess(len(payload["text"]), len(whole_file) // 3)

    def test_read_symbol_reports_a_missing_definition(self):
        result = self.server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "read_symbol", "arguments": {"name": "no_such_symbol"}},
        })["result"]
        self.assertTrue(result.get("isError"))

    def test_project_map_counts_directories_and_finds_entry_points(self):
        payload = self._call("project_map", {"path": str(self.root)})
        dirs = {entry["path"]: entry for entry in payload["dirs"]}
        self.assertIn("src", dirs)
        self.assertEqual(dirs["src"]["files"], 2)
        self.assertIn("code", dirs["src"]["kinds"])
        self.assertIn("README.md", [entry["name"] for entry in payload["entry_points"]])

    def test_a_forward_slash_path_still_finds_the_file(self):
        """Clients build paths with `/`; the index keys them with `\\`."""
        path = str(self.root / "README.md")
        payload = self._call("read_snippet", {"path": path.replace("\\", "/")})
        self.assertIn("Project", payload["text"])


if __name__ == "__main__":
    unittest.main()
