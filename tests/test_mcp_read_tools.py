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
        store_mod.clear_bm25_cache()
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


def test_read_symbol_qualified_path_uses_same_unicode_matching_as_find_symbol(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    path = root / "fixture.py"
    symbol = "func\u0411"
    lookup = "func\u0431"
    path.write_text(f"def {symbol}():\n    return 'fixture'\n", encoding="utf-8")
    config = IndexConfig(home=tmp_path / "home")
    db = tmp_path / "index.db"
    embedder = HashingEmbedder()
    with Store(db, embedder.name, embedder.dim) as store:
        run_index([root], config, store, embedder)
    server = McpServer(db, config)

    def call(name, arguments):
        result = server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })["result"]
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    try:
        found = call("find_symbol", {"name": lookup})
        assert found["definitions"][0]["symbol"] == symbol
        original = call("read_symbol", {"name": symbol, "path": str(path)})
        folded = call("read_symbol", {"name": lookup, "path": str(path)})
        assert folded == original
        assert "return 'fixture'" in folded["text"]
    finally:
        server.close()
        store_mod.clear_bm25_cache()


def test_read_symbol_includes_brace_closer_without_next_definition(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    path = root / "fixture.js"
    body = (
        "export function fixture() {\n"
        "  if (true) {\n"
        "    return 17;\n"
        "  }\n"
        "}\n"
    )
    path.write_text(body + "\nexport function unrelated() { return 49; }\n", encoding="utf-8")
    config = IndexConfig(home=tmp_path / "home")
    db = tmp_path / "index.db"
    embedder = HashingEmbedder()
    with Store(db, embedder.name, embedder.dim) as store:
        run_index([root], config, store, embedder)
    server = McpServer(db, config)
    try:
        result = server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "read_symbol", "arguments": {"name": "fixture", "path": str(path)}},
        })["result"]
        assert not result.get("isError"), result
        data = json.loads(result["content"][0]["text"])
        assert data["text"] == body
        assert data["truncated"] is False
    finally:
        server.close()
        store_mod.clear_bm25_cache()


def test_read_symbol_multiline_python_signature_keeps_body(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    path = root / "fixture.py"
    body = (
        "def fixture(\n"
        "    config: dict = {'key': 'value'},  # colon: belongs to a comment\n"
        "    limit: int = 17,\n"
        ") -> int:\n"
        "    return limit\n"
    )
    path.write_text(body + "\n\ndef unrelated():\n    return 49\n", encoding="utf-8")
    config = IndexConfig(home=tmp_path / "home")
    db = tmp_path / "index.db"
    embedder = HashingEmbedder()
    with Store(db, embedder.name, embedder.dim) as store:
        run_index([root], config, store, embedder)
    server = McpServer(db, config)
    try:
        # Both path-qualified and name-only readers use the same body extractor.
        for arguments in ({"name": "fixture", "path": str(path)}, {"name": "fixture"}):
            result = server.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "read_symbol", "arguments": arguments},
            })["result"]
            assert not result.get("isError"), result
            data = json.loads(result["content"][0]["text"])
            assert data["text"].rstrip() == body.rstrip()
            assert data["truncated"] is False
    finally:
        server.close()
        store_mod.clear_bm25_cache()


def test_multiline_symbol_reader_keeps_character_budget():
    from core.mcp import _symbol_body

    text = "def fixture(\n    value: int,\n):\n    return " + "x" * 250
    result = _symbol_body(text, 1, 200, "fixture.py")
    assert len(result) == 200
    assert result.endswith("\u2026")
    assert "):" in result


def test_read_symbol_exact_budget_reports_omitted_body_lines(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    path = root / "fixture.py"

    def exact_prefix(name):
        prefix = f"def {name}():\n    value = '"
        return prefix + "x" * (200 - len(prefix) - 2) + "'\n"

    continued = exact_prefix("continued")
    complete = exact_prefix("complete")
    assert len(continued) == len(complete) == 200
    path.write_text(continued + "    return value\n" + complete +
                    "def unrelated():\n    return 17\n", encoding="utf-8")
    config = IndexConfig(home=tmp_path / "home")
    db = tmp_path / "index.db"
    embedder = HashingEmbedder()
    with Store(db, embedder.name, embedder.dim) as store:
        run_index([root], config, store, embedder)
    server = McpServer(db, config)
    try:
        for name, prefix, truncated in (("continued", continued, True),
                                        ("complete", complete, False)):
            for qualification in ({}, {"path": str(path)}):
                result = server.handle({
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "read_symbol", "arguments": {
                        "name": name, "max_chars": 200, **qualification}},
                })["result"]
                assert not result.get("isError"), result
                data = json.loads(result["content"][0]["text"])
                assert data["truncated"] is truncated
                assert data["text"] == (prefix[:199] + "\u2026" if truncated else prefix)
    finally:
        server.close()
        store_mod.clear_bm25_cache()


def test_read_snippet_truncated_flag_tracks_omitted_indexed_text(tmp_path):
    db = tmp_path / "index.db"
    config = IndexConfig(home=tmp_path / "home")
    embedder = HashingEmbedder()
    complete = "a" * 200
    tail = "prefix " * 100 + "needle"
    short = "short indexed text"
    with Store(db, embedder.name, embedder.dim) as store:
        for index, (name, body) in enumerate((("complete.txt", complete),
                                              ("late.txt", tail),
                                              ("short.txt", short)), start=1):
            fid = store.upsert_file(str(tmp_path / name), len(body), index, str(index), "text")
            store.replace_chunks(fid, [body], None)
        store.commit()
    server = McpServer(db, config)
    try:
        cases = [
            ("complete.txt", "", complete, False),
            ("late.txt", "needle", tail[-(len("needle") + 200 // 3):], True),
            ("late.txt", "missing", tail[:200], True),
            ("short.txt", "", short, False),
        ]
        actual_flags = []
        for name, query, expected, _ in cases:
            result = server.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "read_snippet", "arguments": {
                    "path": str(tmp_path / name), "query": query, "max_chars": 200}},
            })["result"]
            assert not result.get("isError"), result
            data = json.loads(result["content"][0]["text"])
            assert data["text"] == expected
            actual_flags.append(data["truncated"])
        assert actual_flags == [case[3] for case in cases]
    finally:
        server.close()
        store_mod.clear_bm25_cache()


def test_read_snippet_maps_lowercase_match_offset_to_original_text(tmp_path):
    db = tmp_path / "index.db"
    config = IndexConfig(home=tmp_path / "home")
    embedder = HashingEmbedder()
    text = "\u0130" * 300 + "\nNeedle crucial context\n" + "tail " * 100
    plain = "prefix " * 50 + "\nNeedle ordinary context\n" + "tail " * 100
    with Store(db, embedder.name, embedder.dim) as store:
        for index, (name, body) in enumerate((("expanded.txt", text), ("ordinary.txt", plain)), start=1):
            fid = store.upsert_file(str(tmp_path / name), len(body), index, str(index), "text")
            store.replace_chunks(fid, [body], None)
        store.commit()
    server = McpServer(db, config)
    try:
        for name, body in (("expanded.txt", text), ("ordinary.txt", plain)):
            result = server.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "read_snippet", "arguments": {
                    "path": str(tmp_path / name), "query": "needle", "max_chars": 200}},
            })["result"]
            assert not result.get("isError"), result
            data = json.loads(result["content"][0]["text"])
            start = body.index("Needle") - 200 // 3
            assert data["text"] == body[start:start + 200]
            assert "Needle" in data["text"]
            assert data["truncated"] is True
    finally:
        server.close()
        store_mod.clear_bm25_cache()


if __name__ == "__main__":
    unittest.main()
