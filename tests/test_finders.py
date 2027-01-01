"""The five corpus finders: big, stale, dupes, dead, top.

These are the questions the filesystem answers only by being walked again.
Here the index already holds every column the answer needs, so each finder is
one SQL statement plus a guard — the tests pin the guards, not the SQL.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

import pytest

from core import finders
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import run_index
from core.store import Store


class FinderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name) / "corpus"
        root.mkdir()
        big = root / "huge.bin"
        big.write_bytes(b"Z" * (2 * 1048576))
        tiny = root / "tiny.txt"
        tiny.write_bytes(b"A" * 100)
        cls.copy = root / "copy.bin"
        cls.copy.write_bytes(b"Z" * (2 * 1048576))  # same bytes as huge.bin
        old = root / "ancient.md"
        old.write_text("ancient notes " * 8, encoding="utf-8")
        ancient = time.time() - 400 * 86400
        os.utime(old, (ancient, ancient))
        cls.db = Path(cls.tmp.name) / "index.db"
        embedder = HashingEmbedder()
        store = Store(cls.db, embedder.name, embedder.dim)
        run_index([root], IndexConfig(home=Path(cls.tmp.name) / "home"), store, embedder)
        store.close()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _store(self):
        embedder = HashingEmbedder()
        return Store(self.db, embedder.name, embedder.dim, readonly=True)

    def test_big_sorts_by_size_and_respects_the_floor(self):
        store = self._store()
        try:
            rows = finders.biggest(store.conn, min_mb=1.0)
        finally:
            store.close()
        self.assertEqual(sorted(r.name for r in rows), ["copy.bin", "huge.bin"])
        self.assertTrue(all(r.size >= 1048576 for r in rows))
        store = self._store()
        try:
            rows = finders.biggest(store.conn, min_mb=5.0)
        finally:
            store.close()
        self.assertEqual(rows, [])

    def test_stale_finds_only_old_files(self):
        store = self._store()
        try:
            rows = finders.stale(store.conn, days=365)
        finally:
            store.close()
        self.assertEqual([r.name for r in rows], ["ancient.md"])
        store = self._store()
        try:
            rows = finders.stale(store.conn, days=500)
        finally:
            store.close()
        # a 400-day-old file is not stale for a 500-day window
        self.assertNotIn("ancient.md", [r.name for r in rows])

    def test_dupes_groups_by_content_hash(self):
        store = self._store()
        try:
            rows = finders.duplicates(store.conn)
        finally:
            store.close()
        names = {r.name for r in rows}
        self.assertEqual(names, {"huge.bin", "copy.bin"})
        self.assertEqual(rows[0].score, 2)  # two copies of the same bytes

    def test_dupes_never_treats_unhashed_name_only_files_as_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with Store(root / "fixture.db") as store:
                for name, content, digest in (
                    ("first.bin", b"first", ""),
                    ("second.mp4", b"second", ""),
                    ("legacy-empty.bin", b"third", b""),
                    ("copy-a.txt", b"same", hashlib.sha256(b"same").digest()),
                    ("copy-b.txt", b"same", hashlib.sha256(b"same").digest()),
                ):
                    path = root / name
                    path.write_bytes(content)
                    store.record_name_only(str(path), len(content), 1.0, digest, "other")
                store.commit()
                rows = finders.duplicates(store.conn)
                self.assertEqual({row.name for row in rows}, {"copy-a.txt", "copy-b.txt"})
                self.assertTrue(all(row.score == 2 for row in rows))

    def test_dead_zero_limit_has_no_prune_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with Store(root / "fixture.db") as store:
                store.record_name_only(str(root / "missing.txt"), 12, 1.0, "", "other")
                store.commit()
                self.assertEqual(finders.dead_paths(store.conn, limit=0), [])

    def test_dead_lists_missing_paths_and_prunes_them(self):
        # a file indexed but then deleted from disk
        gone = Path(self.tmp.name) / "corpus" / "doomed.txt"
        gone.write_text("delete me " * 8, encoding="utf-8")
        embedder = HashingEmbedder()
        store = Store(self.db, embedder.name, embedder.dim)
        run_index([gone.parent], IndexConfig(home=Path(self.tmp.name) / "home"),
                  store, embedder)
        before = store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        store.close()
        gone.unlink()

        store = Store(self.db, embedder.name, embedder.dim, readonly=True)
        try:
            rows = finders.dead_paths(store.conn)
            self.assertIn("doomed.txt", [r.name for r in rows])
        finally:
            store.close()

        store = Store(self.db, embedder.name, embedder.dim)
        try:
            removed = finders.prune_dead(store, rows)
            after = store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        finally:
            store.close()
        self.assertEqual(removed, 1)
        self.assertEqual(after, before - 1)

    def test_top_ranks_by_opens(self):
        store = Store(self.db, _embedder_name := HashingEmbedder().name,
                      _embedder_dim := HashingEmbedder().dim)
        try:
            # Clear usage first: this class shares one index across tests, and
            # a row left by another finder must not decide the top rank.
            store.conn.execute("DELETE FROM usage")
            row = store.conn.execute(
                "SELECT id FROM files WHERE name = 'huge.bin'").fetchone()
            self.assertIsNotNone(row, "the fixture must index huge.bin")
            store.conn.execute(
                "INSERT INTO usage(file_id, opens, last_open) VALUES (?, 7, ?)",
                (row[0], time.time()))
            store.conn.commit()
        finally:
            store.close()
        store = self._store()
        try:
            rows = finders.most_opened(store.conn)
        finally:
            store.close()
        self.assertEqual(rows[0].name, "huge.bin")
        self.assertEqual(rows[0].score, 7)


if __name__ == "__main__":
    unittest.main()


@pytest.mark.parametrize("partial", [False, True])
def test_duplicate_covering_nomination_matches_canonical_orphans_and_ties(partial):
    with sqlite3.connect(":memory:") as conn:
        conn.executescript("""
            CREATE TABLE dirs(dir_id INTEGER PRIMARY KEY, path TEXT);
            CREATE TABLE file_rows(id INTEGER PRIMARY KEY, dir_id INTEGER, name TEXT,
                kind TEXT, size INTEGER, mtime REAL, sha256 BLOB);
            CREATE INDEX idx_files_sha256 ON file_rows(sha256);
            CREATE VIEW files AS SELECT id, d.path || '/' || r.name AS path,
                name, kind, size, mtime, sha256 FROM file_rows r JOIN dirs d USING(dir_id);
            INSERT INTO dirs VALUES (1, '/synthetic'), (2, '/other');
        """)
        rows = [(i, 1, f"unique-{i}", "text", 200, 1.0, i.to_bytes(4, "big"))
                for i in range(1, 1200)]
        # Equal-sized groups exercise existing sort ties and cutoff. An orphan
        # sharing a digest must not increase the canonical duplicate count.
        for i in range(1200, 1220):
            rows.append((i, 1 + i % 2, f"duplicate-{i}", "text", 500, 1.0, b"copy" + bytes([i % 5])))
        rows.extend([(1220, 99, "orphan-copy", "text", 500, 1.0, b"copy\x01"),
                     (1221, 99, "orphan-unique", "text", 200, 1.0, (42).to_bytes(4, "big"))])
        if partial:
            conn.execute("DROP INDEX idx_files_sha256")
            conn.execute("CREATE INDEX idx_files_sha256 ON file_rows(sha256) WHERE length(sha256) > 0")
        rows.extend([(1222, 1, "empty-text", "text", 200, 1.0, ""),
                     (1223, 1, "empty-text-copy", "text", 200, 1.0, ""),
                     (1224, 1, "empty-blob", "text", 200, 1.0, b""),
                     (1225, 1, "empty-blob-copy", "text", 200, 1.0, b"")])
        conn.executemany("INSERT INTO file_rows VALUES (?,?,?,?,?,?,?)", rows)
        assert finders._sparse_duplicate_hashes(conn)
        baseline = ("SELECT f.path, f.name, f.kind, f.size, f.mtime, d.copies AS score "
                    "FROM files f JOIN (SELECT sha256, COUNT(*) AS copies FROM files "
                    "WHERE length(sha256) > 0 GROUP BY sha256 HAVING COUNT(*) > 1) d "
                    "ON d.sha256 = f.sha256 WHERE length(f.sha256) > 0 ORDER BY d.copies DESC, f.size DESC")
        for limit in (0, 1, 3, 10, 50, -1):
            assert finders.duplicates(conn, limit) == finders._rows(conn, baseline, (), limit)
        assert len(finders.duplicates(conn)) == 20
        assert all(hit.score == 4 for hit in finders.duplicates(conn))
        # The dense guard returns the old query plan, and a legacy files
        # table is never interpreted via an unrelated raw nomination table.
        conn.execute("UPDATE file_rows SET sha256=?", (b"dense",))
        assert not finders._sparse_duplicate_hashes(conn)
        assert finders.duplicates(conn) == finders._rows(conn, baseline)
        conn.execute("DROP VIEW files")
        conn.execute("CREATE TABLE files AS SELECT '/legacy' AS path, * FROM file_rows")
        assert not finders._sparse_duplicate_hashes(conn)
        assert finders.duplicates(conn) == finders._rows(conn, baseline)
