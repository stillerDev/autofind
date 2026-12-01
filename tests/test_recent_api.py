"""Recent-file feed for the minimal menu: real indexed rows, newest first.

The menu needs files a person actually touched, ordered by last open with the
index timestamp as the fallback. The feed is read-only and bounded.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import api
from core.embed import HashingEmbedder
from core.store import Store


class RecentFeedTests(unittest.TestCase):
    def _feed(self, rows):
        """rows: (file_id, name, indexed_at, mtime, last_open, kind) tuples."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "index.db"
            embedder = HashingEmbedder()
            store = Store(db, embedder.name, embedder.dim)
            try:
                store.conn.execute("INSERT INTO dirs(dir_id, path) VALUES(1, 'C:\\corpus')")
                for file_id, name, indexed, mtime, last_open, kind in rows:
                    store.conn.execute(
                        "INSERT INTO file_rows(id, dir_id, name, size, mtime, sha256, kind, indexed_at) "
                        "VALUES(?, 1, ?, 12, ?, x'01', ?, ?)",
                        (file_id, name, mtime, kind, indexed),
                    )
                    store.conn.execute(
                        "INSERT INTO usage(file_id, opens, last_open) VALUES(?, 1, ?)",
                        (file_id, last_open),
                    )
                store.commit()
            finally:
                store.close()

            handler = object.__new__(api.Handler)
            captured: dict = {}
            handler._json = lambda payload: captured.update(payload)
            handler._error = lambda message, status=400: captured.update(error=message)

            def open_store():
                return Store(db, embedder.name, embedder.dim)

            with patch.object(api.Handler, "_store", side_effect=open_store):
                api.Handler._recent(handler, self._query)

            self.assertNotIn("error", captured)
            return captured.get("recent", [])

    _query = {"limit": ["10"]}

    def test_recent_uses_last_open_then_index_time(self):
        self._query = {"limit": ["3"]}
        recent = self._feed([
            (1, "old.py", 10.0, 10.0, 0, "code"),
            (2, "opened.js", 5.0, 5.0, 900.0, "code"),
            (3, "new.json", 20.0, 20.0, 0, "code"),
        ])
        self.assertEqual([item["name"] for item in recent], ["opened.js", "new.json", "old.py"])
        self.assertEqual(recent[0]["file_id"], 2)
        self.assertEqual(recent[0]["ext"], "js")
        self.assertIn("path", recent[0])

    def test_recent_filters_by_docs_kind(self):
        self._query = {"limit": ["10"], "kind": ["docs"]}
        recent = self._feed([
            (1, "doc.pdf", 10.0, 10.0, 900.0, "pdf"),
            (2, "pic.png", 20.0, 20.0, 800.0, "image"),
            (3, "notes.txt", 30.0, 30.0, 700.0, "text"),
        ])
        self.assertEqual([item["name"] for item in recent], ["doc.pdf", "notes.txt"])

    def test_recent_filters_by_image_kind(self):
        self._query = {"limit": ["10"], "kind": ["image"]}
        recent = self._feed([
            (1, "doc.pdf", 10.0, 10.0, 900.0, "pdf"),
            (2, "pic.png", 20.0, 20.0, 800.0, "image"),
        ])
        self.assertEqual([item["name"] for item in recent], ["pic.png"])

    def test_recent_filters_screenshots_by_name(self):
        self._query = {"limit": ["10"], "kind": ["screenshot"]}
        recent = self._feed([
            (1, "Снимок экрана 2025-01-01.png", 10.0, 10.0, 900.0, "image"),
            (2, "Screenshot (2).png", 20.0, 20.0, 800.0, "image"),
            (3, "vacation.jpg", 30.0, 30.0, 700.0, "image"),
            (4, "report.pdf", 40.0, 40.0, 600.0, "pdf"),
        ])
        self.assertEqual(
            [item["name"] for item in recent],
            ["Снимок экрана 2025-01-01.png", "Screenshot (2).png"],
        )

    def test_recent_can_sort_oldest_first(self):
        self._query = {"limit": ["10"], "order": ["asc"]}
        recent = self._feed([
            (1, "old.py", 10.0, 10.0, 100.0, "code"),
            (2, "new.js", 5.0, 5.0, 900.0, "code"),
        ])
        self.assertEqual([item["name"] for item in recent], ["old.py", "new.js"])


if __name__ == "__main__":
    unittest.main()
