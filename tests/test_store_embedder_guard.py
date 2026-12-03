"""A read-only Store must refuse an embedder the index was not built with.

The writable constructor called `_check_embedder`; the readonly branch skipped
it. Search, MCP and eval all open readonly, so a model switch silently mixed
two vector spaces and destroyed ranking instead of failing loudly.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.store import Store


class EmbedderGuardTests(unittest.TestCase):
    def test_readonly_open_rejects_a_different_embedder(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Path(tmp) / "index.db"
            writer = Store(db, "hashing-384", 384)
            writer.close()
            with self.assertRaisesRegex(RuntimeError, "index built with embedder"):
                Store(db, "static-e5", 384, readonly=True)

    def test_readonly_open_accepts_the_same_embedder(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Path(tmp) / "index.db"
            writer = Store(db, "hashing-384", 384)
            writer.close()
            reader = Store(db, "hashing-384", 384, readonly=True)
            reader.close()
