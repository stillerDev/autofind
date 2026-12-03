"""Five ways to make file work cheaper without making the answer worse.

Short file IDs replace long Windows paths after a one-time map; a repeated
snippet is shown once; a folder answers with its entities instead of a file
listing; one call searches, reads and answers; and a hard character budget
asks for a narrower question instead of dumping everything.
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
from core.mcp import _collapse_snippets, McpServer
from core.store import Store

PAD = "\n".join(f"# padding line {index}" for index in range(40))
SHARED = "Shared handbook notice boilerplate for every chapter. " * 8


def document(extra: str) -> str:
    return extra + "\n" + SHARED + "\n" + PAD + "\n"


class AdvancedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(cls.tmp.name)
        cls.root = base / "proj_v1%2"
        (cls.root / "src").mkdir(parents=True)
        (cls.root / "docs").mkdir()
        (cls.root / "src" / "app.py").write_text(
            "def parse(text):\n    \"\"\"Parse the config.\"\"\"\n    return text\n\n"
            "def build_report(path):\n    return path\n\n"
            "class Config:\n    pass\n\n" + PAD,
            encoding="utf-8",
        )
        (cls.root / "src" / "util.py").write_text(
            "def helper():\n    return 1\n\n" + PAD, encoding="utf-8")
        cls.budget = cls.root / "docs" / "budget.txt"
        cls.budget.write_text(document("Q3 budget approved: 42000 for migration"), encoding="utf-8")
        (cls.root / "docs" / "notes.txt").write_text(document("Chapter notes"), encoding="utf-8")
        (cls.root / "docs" / "manual.txt").write_text(document("User manual"), encoding="utf-8")
        cls.config = IndexConfig(home=base / "home")
        cls.config.home.mkdir(parents=True, exist_ok=True)
        (cls.config.home / "index-rules.json").write_text(
            json.dumps({"roots": {str(cls.root): {"enabled": True}}, "exclusions": []}),
            encoding="utf-8",
        )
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

    def _result(self, name: str, arguments: dict) -> dict:
        return self.server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })["result"]

    def _call(self, name: str, arguments: dict) -> dict:
        return json.loads(self._result(name, arguments)["content"][0]["text"])

    def _reset_ids(self) -> None:
        self.server._path_to_id.clear()
        self.server._id_to_path.clear()
        self.server._seen_ids.clear()

    # ------------------------------------------------------------ short IDs

    def test_short_ids_come_with_a_one_time_map(self):
        self._reset_ids()
        first = self._call("search", {"query": "budget", "short_paths": True})
        self.assertTrue(first["hits"])
        self.assertTrue(first["files"], "new IDs must be explained once")
        for hit in first["hits"]:
            self.assertIn("file", hit)
            self.assertNotIn("path", hit)
            self.assertRegex(hit["file"], r"^f\d+$")
            self.assertIn(hit["file"], first["files"])
            self.assertTrue(first["files"][hit["file"]])
        second = self._call("search", {"query": "budget", "short_paths": True})
        self.assertNotIn("files", second, "known IDs are not billed twice")

    def test_a_short_id_works_as_a_path_argument(self):
        self._reset_ids()
        payload = self._call("search", {"query": "budget", "short_paths": True})
        token = next(key for key, path in payload["files"].items()
                     if Path(path).name == "budget.txt")
        read = self._call("read_matches", {"path": token, "query": "budget approved"})
        self.assertIn("42000", read["lines"][0]["text"])
        self.assertEqual(read["path"], str(self.budget))

    def test_default_search_still_returns_paths(self):
        hit = self._call("search", {"query": "budget"})["hits"][0]
        self.assertIn("path", hit)
        self.assertNotIn("file", hit)

    # -------------------------------------------------------- boilerplate

    def test_identical_snippets_are_shown_once(self):
        hits = [
            {"path": "a.txt", "snippet": "Same legal notice about licensing."},
            {"path": "b.txt", "snippet": "same   legal notice about licensing."},
            {"path": "c.txt", "snippet": "A different answer."},
        ]
        collapsed = _collapse_snippets(hits)
        self.assertEqual(collapsed, 1)
        self.assertEqual(hits[1], {"path": "b.txt", "same_as": 0})
        self.assertIn("snippet", hits[0])
        self.assertIn("snippet", hits[2])

    def test_repeated_search_snippets_are_counted_in_the_answer(self):
        payload = self._call("search", {"query": "boilerplate"})
        self.assertGreaterEqual(len(payload["hits"]), 2)
        self.assertIn("snippets_collapsed", payload)

    # -------------------------------------------------------- folder brief

    def test_folder_brief_names_entities_not_files(self):
        payload = self._call("project_map", {"path": str(self.root), "brief": True})
        names = {item["name"] for item in payload["entities"]}
        self.assertTrue({"parse", "Config", "helper"} & names)
        self.assertNotIn("entry_points", payload)
        self.assertLessEqual(len(payload["dirs"]), 3)
        self.assertLess(len(json.dumps(payload)), 1200)
        for item in payload["entities"]:
            self.assertFalse(Path(item["file"]).is_absolute())

    def test_full_map_is_still_available(self):
        payload = self._call("project_map", {"path": str(self.root)})
        self.assertIn("entry_points", payload)

    # -------------------------------------------------------------- answer

    def test_one_call_answers_with_a_path_and_line(self):
        payload = self._call("answer", {"query": "budget approved"})
        self.assertIn("42000", payload["answer"])
        self.assertIn("source", payload)
        self.assertEqual(payload["source"]["path"], str(self.budget))
        self.assertGreater(payload["source"]["line"], 0)
        self.assertLess(len(json.dumps(payload)), 900)

    def test_answer_can_use_short_ids_too(self):
        self._reset_ids()
        payload = self._call("answer", {"query": "budget approved", "short_paths": True})
        self.assertIn("file", payload["source"])
        self.assertRegex(payload["source"]["file"], r"^f\d+$")
        self.assertIn(payload["source"]["file"], payload["files"])

    def test_a_hard_budget_asks_for_a_narrower_question(self):
        payload = self._call("answer", {"query": "boilerplate", "max_chars": 200})
        self.assertTrue(payload["need_narrower"])
        self.assertIn("hint", payload)
        self.assertNotIn("answer", payload)
        self.assertLessEqual(len(payload["preview"]), 160)

    def test_search_can_refuse_to_dump_a_long_page(self):
        payload = self._call("search", {"query": "padding", "max_chars": 300})
        self.assertTrue(payload["need_narrower"])
        self.assertNotIn("hits", payload)

    def test_a_refused_answer_does_not_burn_the_id_map(self):
        self._reset_ids()
        refused = self._call("answer", {
            "query": "boilerplate", "max_chars": 200, "short_paths": True})
        self.assertTrue(refused["need_narrower"])
        later = self._call("answer", {"query": "budget approved", "short_paths": True})
        self.assertIn("files", later, "the agent still needs the map after a refusal")

    def test_empty_answer_says_what_to_try(self):
        payload = self._call("answer", {"query": "zzqqxxnothinghere"})
        self.assertIsNone(payload["answer"])
        self.assertIn("hint", payload)


if __name__ == "__main__":
    unittest.main()
