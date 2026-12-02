"""The MCP server must work on a sealed index.

Paranoid mode encrypts every chunk, so a reader that never unwraps the vault
key answers every text search with `VaultError: the index is sealed but the
vault key is not loaded`. That is exactly the state an MCP client starts in:
a fresh process, no UI, nobody to type a passphrase. The desktop app loads the
key at boot; the stdio server has to do the same or the tool is dead on any
machine where the user turned paranoid mode on.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import store as store_mod
from core import vault as vault_mod
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import run_index
from core.mcp import McpServer
from core.store import Store


class SealedMcpTests(unittest.TestCase):
    def setUp(self):
        # The sealed BM25 sidecar is memory-mapped into a module-level cache;
        # a stale mapping keeps the temp file locked on Windows.
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name

    def tearDown(self):
        for key in ("index", "key", "fp", "building_fp", "stale_fp"):
            store_mod._BM25[key] = None
        # The vault is a process-wide singleton: leaving one installed seals
        # whatever the next test writes.
        vault_mod._CURRENT = None
        self._tmp.cleanup()

    def _sealed(self, tmp: str):
        root = Path(tmp) / "corpus"
        root.mkdir()
        (root / "budget.txt").write_text(
            "квартальный бюджет проекта на март", encoding="utf-8")
        config = IndexConfig(home=Path(tmp) / "home")
        embedder = HashingEmbedder()
        db = Path(tmp) / "index.db"
        store = Store(db, embedder.name, embedder.dim)
        run_index([root], config, store, embedder)
        vault_mod.enable(config.home)
        store.seal_index()
        store.close()
        return db, config

    def _call(self, db, config, name: str, arguments: dict) -> dict:
        # A client process starts with no vault in memory.
        with patch.object(vault_mod, "_CURRENT", None):
            self.assertIsNone(vault_mod.current())
            server = McpServer(db, config)
            try:
                response = server.handle({
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                })
            finally:
                server.close()
        return json.loads(response["result"]["content"][0]["text"])

    def test_search_returns_text_from_a_sealed_index(self):
        db, config = self._sealed(self.tmp)
        payload = self._call(db, config, "search", {"query": "бюджет"})
        self.assertNotIn("VaultError", json.dumps(payload, ensure_ascii=False))
        self.assertTrue(payload["hits"], payload)
        self.assertIn("бюджет", payload["hits"][0]["snippet"].lower())

    def test_read_snippet_returns_text_from_a_sealed_index(self):
        db, config = self._sealed(self.tmp)
        path = str(Path(self.tmp) / "corpus" / "budget.txt")
        payload = self._call(db, config, "read_snippet", {"path": path, "query": "март"})
        self.assertNotIn("VaultError", json.dumps(payload, ensure_ascii=False))
        self.assertIn("март", payload["text"].lower())


if __name__ == "__main__":
    unittest.main()
