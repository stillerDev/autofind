"""An exact identifier must outrank files that merely contain its halves.

`shift_carry` tokenizes to `shift` + `carry`, and both are common words. A
processor definition that mentions "shift" four hundred times beats the one
file that actually defines `shift_carry`, so an agent asking "where is
shift_carry" gets a page of near-misses. Grep finds it instantly, which makes
the whole MCP surface worse than useless for the most common agent question.

The fix is to index the compound as a term of its own: rare, high-IDF, and
matched exactly.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from core import store as store_mod
from core import vault as vault_mod
from core.bm25 import InRamBM25, tokenize
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import run_index
from core.mcp import McpServer
from core.store import Store

NOISE = "\n".join(
    f"shift register {index}: the carry flag shifts left, then carry propagates."
    for index in range(400)
)


class CompoundIdentifierTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name

    def tearDown(self):
        store_mod.clear_bm25_cache()
        self._tmp.cleanup()

    def test_tokenize_keeps_the_whole_identifier(self):
        tokens = tokenize("set shift_carry to zoom_camera_1_to_1")
        self.assertIn("shift_carry", tokens)
        self.assertIn("zoom_camera_1_to_1", tokens)
        # the parts stay: prefix search and partial queries still work
        self.assertIn("shift", tokens)
        self.assertIn("carry", tokens)

    def test_bm25_boundary_ties_are_opt_in(self):
        index = InRamBM25.build([
            (10, "common"), (20, "common"), (30, "common"), (40, "common"),
        ])
        self.assertEqual(len(index.search("common", 2)), 2)
        tied = index.search("common", 2, include_ties=True)
        self.assertEqual(len(tied), 4)
        self.assertEqual(len({score for _, score in tied}), 1)
        self.assertIsNone(index.search("common", 2, include_ties=True, max_ties=2))

    def test_one_token_scores_once_not_per_prefix_expansion(self):
        """A document is not more relevant for owning more word variants.

        Prefix expansion scores a posting per matching vocabulary term, so a
        file with `shift`, `shifting`, `shifted` and `shiftless` used to score
        four times for the single token "shift". On the real index that put
        Python's `encodings/aliases.py` (full of `shift_jis` names) above the
        file that actually defines `shift_carry`, 109 points to 30.
        """
        index = InRamBM25.build([
            (1, "shift shifting shifted shiftless"),
            (2, "shift shifting shifted"),
            (3, "shift carry"),
            (4, "shiftless"),
        ])
        scores = dict(index.search("shift", 10))
        # Document 1 owns four variants, document 4 only the rarest one.
        # Scoring once per token means 1 cannot beat 4 — it is 4 plus filler.
        self.assertLessEqual(
            scores[1], scores[4],
            "a fourth variant must not add a fourth score",
        )
        # separate query tokens still add up: matching both words is better
        # than matching one, which is the whole point of a multi-word query
        both = dict(index.search("shift carry", 10))
        self.assertGreater(both[3], both[2])

    def test_exact_identifier_ranks_above_noise(self):
        root = Path(self.tmp) / "corpus"
        root.mkdir()
        # Four hundred lines about shifting and carrying, in one big file.
        (root / "arm_instructions.sinc").write_text(NOISE, encoding="utf-8")
        (root / "thumbv2.lang").write_text(
            "<register name=\"CY\" />\n<flag name=\"shift_carry\" />\n", encoding="utf-8")
        config = IndexConfig(home=Path(self.tmp) / "home")
        embedder = HashingEmbedder()
        db = Path(self.tmp) / "index.db"
        store = Store(db, embedder.name, embedder.dim)
        run_index([root], config, store, embedder)
        # The user's index is sealed, and sealing is what drops FTS5 and
        # forces the in-RAM BM25 the ranking actually runs on.
        vault_mod.enable(config.home)
        store.seal_index()
        store.reseal_bm25()
        store.close()

        server = McpServer(db, config)
        try:
            payload = json.loads(server.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "search", "arguments": {"query": "shift_carry"}},
            })["result"]["content"][0]["text"])
        finally:
            server.close()
        paths = [hit["path"] for hit in payload["hits"]]
        self.assertTrue(paths, payload)
        self.assertTrue(paths[0].endswith("thumbv2.lang"), paths[:5])

    def test_a_missing_identifier_still_returns_something(self):
        """The filter must not turn a typo into an empty page."""
        root = Path(self.tmp) / "corpus"
        root.mkdir()
        (root / "notes.txt").write_text(
            "the camera view has a zoom control and a 1 to 1 button", encoding="utf-8")
        config = IndexConfig(home=Path(self.tmp) / "home")
        embedder = HashingEmbedder()
        db = Path(self.tmp) / "index.db"
        store = Store(db, embedder.name, embedder.dim)
        run_index([root], config, store, embedder)
        vault_mod.enable(config.home)
        store.seal_index()
        store.reseal_bm25()
        store.close()

        server = McpServer(db, config)
        try:
            payload = json.loads(server.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "search", "arguments": {"query": "zoom_camera_9_to_9"}},
            })["result"]["content"][0]["text"])
        finally:
            server.close()
        self.assertTrue(payload["hits"], payload)


if __name__ == "__main__":
    unittest.main()
