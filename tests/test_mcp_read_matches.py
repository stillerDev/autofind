"""Reading only the matching lines of a document, not a window around one hit.

`read_snippet` centres a 1200-character window on the first match. When a
document is 80 KB and the answer is in four lines scattered through it, the
agent pays for ~1100 characters of neighbours and still misses the other
three. `read_matches` returns just those four lines with their numbers.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import pytest

from core import store as store_mod
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import run_index
from core.mcp import McpServer, _document_lines
from core.store import Store

BOILERPLATE = "This page is part of the Acme handbook. " * 20


def document() -> str:
    lines = []
    for index in range(80):
        lines.append(f"Section {index}: routine notes. {BOILERPLATE[:120]}")
        if index == 12:
            lines.append("Q3 budget approved: 42000 for the migration")
        if index == 47:
            lines.append("Q3 budget revised: 45500 after vendor discount")
        if index == 71:
            lines.append("Q3 budget closed at 45100")
    return "\n".join(lines) + "\n"


class DocumentLinesTests(unittest.TestCase):
    def test_large_document_all_unicode_line_boundaries(self):
        separators = ("\n", "\r", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e",
                      "\x85", "\u2028", "\u2029")
        text = "".join("text \u03a3 \U0001f600" + sep + sep for sep in separators) * 10000
        for suffix in ("", "tail", "\r\n", "\n\n"):
            with self.subTest(suffix=suffix):
                document = text + suffix
                self.assertEqual(list(_document_lines(document)), document.splitlines())

    def test_crlf_straddles_batch_and_long_line_stays_whole(self):
        for position in (65534, 65535, 65536, 65537):
            with self.subTest(position=position):
                document = "head\n" + "a" * (position - 5) + "\r\n" + "b" * 1024 * 1024 + "\nlast"
                self.assertEqual(list(_document_lines(document)), document.splitlines())
        for document in ("", "\r\n", "single", "x" * (1024 * 1024 + 1)):
            self.assertEqual(list(_document_lines(document)), document.splitlines())


class ReadMatchesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(cls.tmp.name)
        cls.root = base / "docs"
        cls.root.mkdir()
        cls.path = cls.root / "handbook.txt"
        cls.path.write_text(document(), encoding="utf-8")
        cls.config = IndexConfig(home=base / "home")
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

    def test_returns_only_the_matching_lines_with_numbers(self):
        payload = self._call("read_matches", {"path": str(self.path), "query": "budget approved"})
        self.assertEqual(payload["matches"], 1)
        self.assertEqual(len(payload["lines"]), 1)
        line = payload["lines"][0]
        self.assertIn("42000", line["text"])
        self.assertIn("Q3", line["text"])
        self.assertEqual(line["n"], 14)

    def test_all_words_must_match_the_same_line(self):
        payload = self._call(
            "read_matches", {"path": str(self.path), "query": "budget nonexistent"})
        self.assertEqual(payload["matches"], 0)
        self.assertIn("hint", payload)

    def test_repeated_matches_are_collected_not_reduced_to_the_first_window(self):
        payload = self._call("read_matches", {"path": str(self.path), "query": "budget"})
        self.assertEqual(payload["matches"], 3)
        self.assertEqual([line["n"] for line in payload["lines"]], [14, 50, 75])

    def test_a_token_budget_caps_the_answer(self):
        payload = self._call("read_matches", {
            "path": str(self.path), "query": "budget", "max_chars": 100,
        })
        self.assertLess(len(payload["lines"]), 3)
        self.assertTrue(payload["truncated"])
        self.assertEqual(payload["matches"], 3)

    def test_it_costs_less_than_a_window_and_far_less_than_the_file(self):
        matches = self._result("read_matches", {
            "path": str(self.path), "query": "budget"})["content"][0]["text"]
        window = self._result("read_snippet", {
            "path": str(self.path), "query": "budget"})["content"][0]["text"]
        whole = self.path.read_text(encoding="utf-8")
        self.assertLess(len(matches), len(window) // 2)
        self.assertLess(len(matches), len(whole) // 20)

    def test_forward_slash_paths_and_missing_file_signposts_work(self):
        payload = self._call("read_matches", {
            "path": str(self.path).replace("\\", "/"), "query": "budget"})
        self.assertEqual(payload["matches"], 3)
        text = self._result("read_matches", {
            "path": str(self.root / "missing.txt"), "query": "budget",
        })["content"][0]["text"]
        self.assertIn("handbook.txt", text)

    def test_answer_keeps_first_two_partial_lines_when_no_exact_match(self):
        payload = self._call("answer", {"query": "budget nonexistent"})
        self.assertIn("42000", payload["answer"])
        self.assertIn("45500", payload["answer"])
        self.assertNotIn("45100", payload["answer"])

    def test_answer_exact_match_after_partial_lines_takes_precedence(self):
        payload = self._call("answer", {"query": "budget closed"})
        self.assertIn("45100", payload["answer"])
        self.assertNotIn("42000", payload["answer"])
        self.assertNotIn("45500", payload["answer"])

    def test_empty_query_is_rejected(self):
        result = self._result("read_matches", {"path": str(self.path), "query": "  "})
        self.assertTrue(result.get("isError"))


def test_long_matching_line_shows_the_actual_query_terms(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    path = root / "fixture.txt"
    path.write_text(
        "ordinary log context " * 22 + "NEEDLE verdict 42 accepted " + "trailing log text " * 22,
        encoding="utf-8",
    )
    config = IndexConfig(home=tmp_path / "home")
    db = tmp_path / "index.db"
    embedder = HashingEmbedder()
    with Store(db, embedder.name, embedder.dim) as store:
        run_index([root], config, store, embedder)
    server = McpServer(db, config)
    try:
        result = server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "read_matches",
                       "arguments": {"path": str(path), "query": "needle verdict"}},
        })["result"]
        assert not result.get("isError"), result
        data = json.loads(result["content"][0]["text"])
        assert data["matches"] == 1
        assert data["lines"][0]["n"] == 1
        excerpt = data["lines"][0]["text"]
        assert "NEEDLE verdict 42" in excerpt
        assert len(excerpt) <= 120
        assert excerpt.startswith("\u2026") and excerpt.endswith("\u2026")
    finally:
        server.close()
        store_mod.clear_bm25_cache()


@pytest.mark.parametrize("unique", [20, 21])
def test_read_matches_reports_the_twenty_line_cap_honestly(tmp_path, unique):
    root = tmp_path / "source"
    root.mkdir()
    path = root / "fixture.txt"
    lines = [f"needle item {i}" for i in range(unique)]
    # Repeated identical tail lines do not count as additional unique matches.
    path.write_text("\n".join(lines + [lines[-1]] * 3), encoding="utf-8")
    config = IndexConfig(home=tmp_path / "home")
    db = tmp_path / "index.db"
    embedder = HashingEmbedder()
    with Store(db, embedder.name, embedder.dim) as store:
        run_index([root], config, store, embedder)
    server = McpServer(db, config)
    try:
        result = server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "read_matches",
                       "arguments": {"path": str(path), "query": "needle", "max_chars": 4000}},
        })["result"]
        assert not result.get("isError"), result
        data = json.loads(result["content"][0]["text"])
        assert data["matches"] == len(data["lines"]) == 20
        assert data["truncated"] is (unique > 20)
        assert [line["text"] for line in data["lines"]] == lines[:20]
    finally:
        server.close()
        store_mod.clear_bm25_cache()


if __name__ == "__main__":
    unittest.main()
