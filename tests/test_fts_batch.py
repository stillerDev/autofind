from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from core.store import Store


class FtsBatchTests(unittest.TestCase):
    def test_partial_flush_failure_rolls_back_and_keeps_rows_for_retry(self):
        class FailAfterOneInsert:
            def __init__(self, connection):
                self.connection = connection
                self.fail = True

            def execute(self, *args):
                return self.connection.execute(*args)

            def executemany(self, sql, rows):
                rows = list(rows)
                if self.fail:
                    self.connection.executemany(sql, rows[:1])
                    self.fail = False
                    raise sqlite3.OperationalError("simulated batch failure")
                return self.connection.executemany(sql, rows)

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "index.db", "hashing-384", 384)
            connection = store.conn
            store._pending_fts_rows = [(1, "first"), (2, "second")]
            store.conn = FailAfterOneInsert(connection)
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError, "simulated batch failure"):
                    store._flush_pending_fts()

                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0],
                    0,
                )
                self.assertEqual(store._pending_fts_rows, [(1, "first"), (2, "second")])

                store._flush_pending_fts()
                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0],
                    2,
                )
                self.assertEqual(store._pending_fts_rows, [])
                store.conn = connection
                store.rollback()
            finally:
                store.conn = connection
                store.close()


if __name__ == "__main__":
    unittest.main()
