"""What makes an agent actually call these tools, not just see them.

Three things decide that, and none of them is the search algorithm:

* whether the client auto-approves the call (tool annotations),
* whether the model knows the grammar and what this index holds (guide),
* whether a failure ends the attempt or hands back the next step
  (error routing, ambiguity, empty results).

A tool that is correct but asks for permission, or answers "not found" to a
path that exists, gets replaced by `rg` on the second try.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import store as store_mod
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import run_index
from core.mcp import TOOLS, McpServer, _like
from core.store import Store

PAD = "\n".join(f"# padding line {index}" for index in range(60))


class AdoptionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(cls.tmp.name)
        cls.root = base / "proj"
        (cls.root / "src").mkdir(parents=True)
        (cls.root / "tools").mkdir()
        (cls.root / "README.md").write_text("# Demo\n\nA project.\n" + PAD, encoding="utf-8")
        # The same name defined twice: `read_symbol` by name alone cannot know
        # which one the agent meant, and must say so instead of guessing.
        (cls.root / "src" / "app.py").write_text(
            "def parse(text):\n    \"\"\"Parse the config.\"\"\"\n    return text\n\n\n" + PAD,
            encoding="utf-8",
        )
        (cls.root / "tools" / "cli.py").write_text(
            "def parse(argv):\n    \"\"\"Parse the command line.\"\"\"\n    return argv\n\n\n" + PAD,
            encoding="utf-8",
        )
        (cls.root / "src" / "util.py").write_text(
            "import os\n\n\ndef helper():\n    return 1\n\n\nclass Config:\n    pass\n\n\n" + PAD,
            encoding="utf-8",
        )
        cls.config = IndexConfig(home=base / "home")
        cls.config.home.mkdir(parents=True, exist_ok=True)
        (cls.config.home / "index-rules.json").write_text(
            json.dumps({"roots": {str(cls.root): {"enabled": True, "exclusions": []}},
                        "exclusions": []}),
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
        store_mod.clear_bm25_cache()
        cls.tmp.cleanup()

    def _result(self, name: str, arguments: dict) -> dict:
        return self.server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })["result"]

    def _call(self, name: str, arguments: dict) -> dict:
        return json.loads(self._result(name, arguments)["content"][0]["text"])

    # ---------------------------------------------------------- annotations

    def test_every_tool_declares_itself_read_only(self):
        """Clients auto-approve on this hint; without it every call is a prompt.

        A permission dialog per search is enough for an agent to stop calling
        the tool and go back to `rg`, whatever the index can do.
        """
        for tool in TOOLS:
            with self.subTest(tool=tool["name"]):
                annotations = tool.get("annotations")
                self.assertIsInstance(annotations, dict)
                self.assertIn("readOnlyHint", annotations)

    def test_only_the_two_acting_tools_are_marked_as_acting(self):
        acting = {tool["name"] for tool in TOOLS
                  if not tool["annotations"]["readOnlyHint"]}
        self.assertEqual(acting, {"open", "tag"})
        for tool in TOOLS:
            if tool["name"] in acting:
                self.assertFalse(tool["annotations"].get("destructiveHint", True))

    # ---------------------------------------------------------------- guide

    def test_guide_says_what_this_index_holds(self):
        payload = self._call("guide", {})
        self.assertEqual([root["path"] for root in payload["roots"]], [str(self.root)])
        self.assertGreaterEqual(payload["roots"][0]["files"], 4)
        self.assertIn("grammar", payload)
        self.assertTrue(payload["examples"])

    def test_guide_is_cheap_enough_to_read_once(self):
        payload = self._call("guide", {})
        self.assertLess(len(json.dumps(payload)), 2500)

    # ---------------------------------------------------------- error paths

    def test_a_path_that_is_missing_names_the_file_that_exists(self):
        """The agent typed the path; a typo must not cost it a second search."""
        missing = str(self.root / "src" / "app2.py")
        text = self._result("read_snippet", {"path": missing})["content"][0]["text"]
        self.assertIn("app.py", text)

    def test_a_path_outside_the_index_says_where_to_look(self):
        text = self._result(
            "read_snippet", {"path": "D:\\nowhere\\notes.txt"})["content"][0]["text"]
        self.assertIn("guide", text)

    def test_a_missing_definition_points_at_search(self):
        text = self._result("read_symbol", {"name": "no_such_thing"})["content"][0]["text"]
        self.assertIn("search", text)

    # --------------------------------------------------------- disambiguation

    def test_read_symbol_names_the_other_files_defining_the_same_name(self):
        payload = self._call("read_symbol", {"name": "parse"})
        self.assertIn("Parse the config", payload["text"])
        self.assertEqual(len(payload["also_in"]), 1)
        self.assertIn("cli.py", payload["also_in"][0])

    def test_read_symbol_with_a_path_reads_that_one(self):
        payload = self._call(
            "read_symbol", {"name": "parse", "path": str(self.root / "tools" / "cli.py")})
        self.assertIn("Parse the command line", payload["text"])
        self.assertNotIn("also_in", payload)

    # ---------------------------------------------------------------- outline

    def test_file_outline_lists_definitions_not_the_file(self):
        path = str(self.root / "src" / "util.py")
        payload = self._call("file_outline", {"path": path})
        names = [entry["name"] for entry in payload["symbols"]]
        self.assertIn("helper", names)
        self.assertIn("Config", names)
        self.assertLess(len(json.dumps(payload)), 600)

    def test_file_outline_says_so_when_there_is_nothing_to_outline(self):
        payload = self._call("file_outline", {"path": str(self.root / "README.md")})
        self.assertEqual(payload["symbols"], [])
        self.assertIn("read_snippet", payload["hint"])

    # ------------------------------------------------------------ empty hits

    def test_a_search_with_no_hits_says_what_to_relax(self):
        payload = self._call("search", {"query": "zzqqxxnothinghere"})
        self.assertEqual(payload["hits"], [])
        self.assertIn("hint", payload)


if __name__ == "__main__":
    unittest.main()


def test_guide_root_counts_match_escaped_canonical_paths(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "guide.db"
    config = IndexConfig(home=tmp_path / "home")
    config.ensure_home()
    base = r"X:\root_%"
    roots = [base, base + r"\nested", base + r"\legacy", r"X:\ROOT_%", r"X:\root_AX", r"X:\missing"]
    # The guide preserves the configured first six roots and exact LIKE
    # escaping, including a legacy basename that contains a separator.
    (config.home / "index-rules.json").write_text(json.dumps({
        "roots": {root: {"enabled": True} for root in roots}, "exclusions": [],
    }), encoding="utf-8")
    with Store(db, e.name, e.dim, ram_bm25=False) as store:
        for i, path in enumerate((base + r"\one.txt", base + r"\nested\two.txt",
                                  base + r"\legacy-row.txt", r"X:\root_AX\other.txt",
                                  base + r"\nested-other\three.txt")):
            fid = store.upsert_file(path, 20, 100000 + i, str(i), "text")
            if i == 2:
                store.conn.execute("UPDATE file_rows SET name=? WHERE id=?", (r"legacy\leaf.txt", fid))
        store.commit()
        original = store.stats()
    server = McpServer(db, config)
    try:
        with patch.object(Store, "stats", side_effect=AssertionError("unused full statistics scan")):
            payload = json.loads(server._guide({})["content"][0]["text"])
        store = server._open()
        assert len(payload["roots"]) == len(roots)
        for item in payload["roots"]:
            expected = store.conn.execute("SELECT COUNT(*) FROM files WHERE path LIKE ? ESCAPE '\\'",
                                          (_like(item["path"].rstrip("\\/") + os.sep) + "%",)).fetchone()[0]
            assert item["files"] == expected
        assert payload["files"] == original["files"]
        assert payload["chunks"] == original["chunks"]
        assert payload["symbols"] == original["symbols"]
        assert payload["db_mb"] == round(db.stat().st_size / 1048576, 1)
    finally:
        server.close()
