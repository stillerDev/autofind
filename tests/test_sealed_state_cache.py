from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.embed import HashingEmbedder
from core.store import Store


class SealedStateCacheTests(unittest.TestCase):
    def test_writer_caches_sealed_flag_and_tracks_updates(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "index.db"
            writer = Store(path, HashingEmbedder().name, HashingEmbedder().dim)
            reader = Store(path, HashingEmbedder().name, HashingEmbedder().dim, readonly=True)
            try:
                statements: list[str] = []
                writer.conn.set_trace_callback(statements.append)
                initial = writer.sealed
                for _ in range(100):
                    self.assertIs(writer.sealed, initial)

                reads = [sql for sql in statements if "SELECT value FROM meta WHERE key = 'sealed'" in sql]
                self.assertLessEqual(len(reads), 1)

                writer.set_meta("sealed", "1")
                writer.commit()
                self.assertTrue(writer.sealed)
                self.assertTrue(reader.sealed)

                writer.set_meta("sealed", "0")
                writer.commit()
                self.assertFalse(writer.sealed)
                self.assertFalse(reader.sealed)
            finally:
                reader.close()
                writer.close()
