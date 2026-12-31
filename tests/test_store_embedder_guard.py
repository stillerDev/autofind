"""A read-only Store must refuse an embedder the index was not built with.

The writable constructor called `_check_embedder`; the readonly branch skipped
it. Search, MCP and eval all open readonly, so a model switch silently mixed
two vector spaces and destroyed ranking instead of failing loudly.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import store as store_mod
from core.store import Store


class _TrackingConnection(sqlite3.Connection):
    closed_by_test = False

    def close(self):
        self.closed_by_test = True
        super().close()


class EmbedderGuardTests(unittest.TestCase):
    def test_readonly_open_rejects_a_different_embedder(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Path(tmp) / "index.db"
            writer = Store(db, "hashing-384", 384)
            writer.close()
            with self.assertRaisesRegex(RuntimeError, "index built with embedder"):
                Store(db, "static-e5", 384, readonly=True)

    def test_a_refused_reader_closes_its_connection(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Path(tmp) / "index.db"
            writer = Store(db, "hashing-384", 384)
            writer.close()
            opened: list[_TrackingConnection] = []
            real_connect = sqlite3.connect

            def connect(*args, **kwargs):
                kwargs.setdefault("factory", _TrackingConnection)
                conn = real_connect(*args, **kwargs)
                opened.append(conn)
                return conn

            with mock.patch.object(store_mod.sqlite3, "connect", connect):
                with self.assertRaisesRegex(RuntimeError, "index built with embedder"):
                    Store(db, "static-e5", 384, readonly=True)
            self.assertTrue(opened)
            self.assertTrue(all(conn.closed_by_test for conn in opened))

    def test_external_migration_writer_closes_on_success_and_sql_error(self):
        from core import store_migrations

        for fail in (False, True):
            with self.subTest(fail=fail):
                conn = sqlite3.connect(":memory:", factory=_TrackingConnection)

                def migrate(_conn, fail=fail):
                    if fail:
                        raise sqlite3.OperationalError("locked")

                with mock.patch.object(store_migrations.sqlite3, "connect", return_value=conn):
                    store_migrations.upgrade_readonly_database(
                        Path("unused.db"), "", migrate,
                    )
                self.assertTrue(conn.closed_by_test)

    def test_readonly_open_accepts_the_same_embedder(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Path(tmp) / "index.db"
            writer = Store(db, "hashing-384", 384)
            writer.close()
            reader = Store(db, "hashing-384", 384, readonly=True)
            reader.close()

    def test_readonly_open_upgrades_older_schema_through_temporary_writer(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Path(tmp) / "index.db"
            writer = Store(db, "hashing-384", 384)
            writer.conn.execute("PRAGMA user_version = 11")
            writer.commit()
            writer.close()

            reader = Store(db, "hashing-384", 384, readonly=True)
            try:
                self.assertEqual(
                    int(reader.conn.execute("PRAGMA user_version").fetchone()[0]), 12,
                )
            finally:
                reader.close()
