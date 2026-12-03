"""MCP prompts and resources: the human-facing half of the surface.

Prompts are what a client shows as `/find` and `/explain-file`; they are not
extra search code, they are a script that makes the model use the cheap chain
(guide -> search -> outline -> one definition) instead of dumping files.
Resources are the same facts attachable as context without a tool call.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

from core import store as store_mod
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import run_index
from core.mcp import McpServer
from core.store import Store


class PromptResourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(cls.tmp.name)
        cls.root = base / "proj"
        (cls.root / "src").mkdir(parents=True)
        (cls.root / "README.md").write_text("# Demo\n\nA project.\n", encoding="utf-8")
        (cls.root / "src" / "app.py").write_text(
            "import os\n\n\ndef build_report(path):\n    return path\n\n\n"
            "class Config:\n    pass\n", encoding="utf-8")
        # An underscore in the folder name used to make project_map return an
        # empty map: the LIKE pattern escaped it but never declared ESCAPE.
        pkg = cls.root / "src" / "my_pkg" / "core"
        pkg.mkdir(parents=True)
        (pkg / "impl.py").write_text("def run():\n    return 1\n" * 20, encoding="utf-8")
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

    def _ask(self, method: str, params: dict | None = None) -> dict:
        response = self.server.handle({
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
        })
        return response

    def _result(self, method: str, params: dict | None = None) -> dict:
        response = self._ask(method, params)
        self.assertIn("result", response, response)
        return response["result"]

    # --------------------------------------------------------- negotiation

    def test_initialize_advertises_prompts_and_resources(self):
        caps = self._result("initialize", {"protocolVersion": "2025-06-18"})["capabilities"]
        self.assertIn("prompts", caps)
        self.assertIn("resources", caps)

    # ------------------------------------------------------------- prompts

    def test_prompts_are_listed_as_slash_commands_with_arguments(self):
        prompts = {row["name"]: row for row in self._result("prompts/list")["prompts"]}
        self.assertIn("find", prompts)
        self.assertIn("explain-file", prompts)
        self.assertIn("project-brief", prompts)
        for row in prompts.values():
            self.assertTrue(row["description"])
            self.assertTrue(row["arguments"])

    def test_find_prompt_scripts_the_cheap_chain(self):
        result = self._result("prompts/get", {
            "name": "find", "arguments": {"what": "quarterly report from June"},
        })
        text = result["messages"][0]["content"]["text"]
        self.assertIn("guide", text)
        self.assertIn("search", text)
        self.assertIn("next_cursor", text)
        self.assertIn("quarterly report from June", text)
        self.assertNotIn("grep", text.split("Do not")[0])

    def test_find_prompt_uses_the_optional_folder(self):
        result = self._result("prompts/get", {
            "name": "find", "arguments": {"what": "report", "where": "Downloads"},
        })
        self.assertIn("Downloads", result["messages"][0]["content"]["text"])

    def test_explain_file_prompt_uses_outline_then_one_body(self):
        result = self._result("prompts/get", {
            "name": "explain-file", "arguments": {"path": str(self.root / "src" / "app.py")},
        })
        text = result["messages"][0]["content"]["text"]
        self.assertIn("file_outline", text)
        self.assertIn("read_symbol", text)
        self.assertIn("app.py", text)

    def test_unknown_prompt_and_missing_argument_are_errors(self):
        unknown = self._ask("prompts/get", {"name": "nope"})
        missing = self._ask("prompts/get", {"name": "find", "arguments": {}})
        self.assertEqual(unknown["error"]["code"], -32602)
        self.assertIn("unknown prompt", unknown["error"]["message"])
        self.assertEqual(missing["error"]["code"], -32602)
        self.assertIn("what", missing["error"]["message"])

    # ----------------------------------------------------------- resources

    def test_resources_list_guide_and_templates_for_map_and_outline(self):
        resources = {row["uri"]: row for row in self._result("resources/list")["resources"]}
        self.assertIn("autofind://guide", resources)
        templates = {row["uriTemplate"] for row in
                     self._result("resources/templates/list")["resourceTemplates"]}
        self.assertIn("autofind://map/{path}", templates)
        self.assertIn("autofind://outline/{path}", templates)

    def test_reading_the_guide_resource_needs_no_tool_call(self):
        contents = self._result("resources/read", {"uri": "autofind://guide"})["contents"]
        payload = json.loads(contents[0]["text"])
        self.assertGreaterEqual(payload["files"], 1)
        self.assertTrue(payload["grammar"])
        self.assertEqual(contents[0]["mimeType"], "application/json")

    def test_map_resource_round_trips_an_encoded_windows_path(self):
        uri = "autofind://map/" + quote(str(self.root), safe="")
        contents = self._result("resources/read", {"uri": uri})["contents"]
        payload = json.loads(contents[0]["text"])
        self.assertEqual(payload["root"], str(self.root))
        self.assertIn("src", {entry["path"] for entry in payload["dirs"]})

    def test_outline_resource_returns_definitions(self):
        uri = "autofind://outline/" + quote(str(self.root / "src" / "app.py"), safe="")
        contents = self._result("resources/read", {"uri": uri})["contents"]
        payload = json.loads(contents[0]["text"])
        self.assertIn("build_report", [entry["name"] for entry in payload["symbols"]])

    def test_project_map_handles_an_underscore_in_the_root_name(self):
        uri = "autofind://map/" + quote(str(self.root / "src" / "my_pkg"), safe="")
        contents = self._result("resources/read", {"uri": uri})["contents"]
        payload = json.loads(contents[0]["text"])
        self.assertIn("core", {entry["path"] for entry in payload["dirs"]})

    def test_unknown_resource_is_an_error(self):
        response = self._ask("resources/read", {"uri": "autofind://nope"})
        self.assertEqual(response["error"]["code"], -32602)
        self.assertIn("unknown resource", response["error"]["message"])

    def test_a_missing_file_in_a_resource_is_an_error_not_a_crash(self):
        uri = "autofind://outline/" + quote(str(self.root / "src" / "missing.py"), safe="")
        response = self._ask("resources/read", {"uri": uri})
        self.assertIn("error", response)
        self.assertIn("app.py", response["error"]["message"])


if __name__ == "__main__":
    unittest.main()
