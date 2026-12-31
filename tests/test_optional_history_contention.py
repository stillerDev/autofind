"""Optional recent-query history must never stall foreground HTTP searches."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from core import api
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


class OptionalHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.config = IndexConfig(home=base / "home")
        self.config.ensure_home()
        self.db = self.config.db_path
        embedder = HashingEmbedder()
        with Store(self.db, embedder.name, embedder.dim) as store:
            store.conn.execute("INSERT INTO dirs(dir_id, path) VALUES(1, ?)", (str(base),))
            for i, name in enumerate(("alpha.txt", "beta.txt", "gamma.txt"), 1):
                (base / name).write_text(name, encoding="utf-8")
                store.conn.execute(
                    "INSERT INTO file_rows(id, dir_id, name, size, mtime, sha256, kind, indexed_at) "
                    "VALUES(?, 1, ?, 10, 1, x'01', 'text', 1)", (i, name),
                )
            store.commit()
        self.server, self.base = api.start_server(self.db, self.config, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self._search("alpha")  # Prewarm ranking and HTTP handlers.

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        if api.STATE.mcp is not None:
            api.STATE.mcp.close()
            api.STATE.mcp = None
        api.close_write_store()
        api.STATE.read_stores.close_all()
        api.NAME_CACHE.clear()
        self.tmp.cleanup()

    def _search(self, q: str, **params):
        with urllib.request.urlopen(
            self.base + "api/search?" + urllib.parse.urlencode({"q": q, **params}), timeout=8
        ) as response:
            return json.load(response)

    def _history(self):
        conn = sqlite3.connect(self.db)
        try:
            return [r[0] for r in conn.execute(
                "SELECT q FROM recent_searches ORDER BY at DESC, rowid DESC"
            )]
        finally:
            conn.close()

    def test_normal_history_order_duplicate_and_warmup(self):
        for i in range(12):
            self._search(f"query{i}")
        self._search("query11", limit=4)  # Distinct URL; same history entry.
        self._search("warmup", warmup=1)
        self.assertEqual(self._history(), [f"query{i}" for i in range(11, 1, -1)])

    def test_search_does_not_wait_on_sqlite_writer(self):
        conn = sqlite3.connect(self.db)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    response = pool.submit(self._search, "beta").result(timeout=2)
                    self.assertEqual(response["hits"][0]["file_id"], 2)
                    self.assertNotIn("beta", self._history())
                finally:
                    conn.rollback()
        finally:
            conn.close()
        self._search("beta", limit=4)
        self.assertEqual(self._history()[0], "beta")

    def test_search_does_not_wait_on_shared_writer_lock(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            with api.STATE.write_store_lock:
                response = pool.submit(self._search, "gamma").result(timeout=2)
                self.assertEqual(response["hits"][0]["file_id"], 3)
                self.assertNotIn("gamma", self._history())
        self._search("gamma", limit=4)
        self.assertEqual(self._history()[0], "gamma")
