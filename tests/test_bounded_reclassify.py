"""Startup kind reclassification stays atomic with bounded keyset pages."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import scanner
from core.store import Store, reclassify_kinds


class BoundedReclassifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'index.db'
        self.writer = Store(self.db, ram_bm25=False)
        self.addCleanup(self.writer.close)
        d = self.writer.conn.execute('INSERT INTO dirs(path) VALUES(?)', ('C:/Synthetic',)).lastrowid
        # Gaps, negative and zero IDs exercise first-page handling and ensure
        # the cursor key does not accidentally use a zero lower bound.
        self.rows = []
        for i in range(2500):
            fid = i * 2 - 20
            suffix, old, expected = [('.txt', 'other', 'text'), ('.PNG', 'other', 'image'),
                                     ('.mp4', 'text', 'other'), ('.zzz', 'code', 'code'),
                                     ('.py', 'code', 'code')][i % 5]
            self.rows.append((fid, f'file-{i}{suffix}', old, expected))
        # Last record's extension can force an error after earlier pages wrote.
        self.rows.append((9000, 'last.latefailure', 'other', 'other'))
        self.writer.conn.executemany(
            'INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at) VALUES(?,?,?,?,?,?,?,?)',
            [(fid, d, name, 12, 0, b'', old, 0) for fid, name, old, _ in self.rows],
        )
        self.writer.conn.commit()

    def kinds(self):
        return list(map(tuple, self.writer.conn.execute('SELECT id,kind FROM file_rows ORDER BY id')))

    def test_exact_pages_and_revision_once(self):
        expected = [(fid, fresh) for fid, _, _, fresh in self.rows]
        old_revision = int(self.writer.get_meta('name_path_revision') or 0)
        expected_changed = sum(old != fresh for _, _, old, fresh in self.rows)
        self.assertEqual(reclassify_kinds(self.db), expected_changed)
        self.assertEqual(self.kinds(), expected)
        self.assertEqual(int(self.writer.get_meta('name_path_revision') or 0), old_revision + 1)
        self.assertEqual(reclassify_kinds(self.db), 0)
        self.assertEqual(int(self.writer.get_meta('name_path_revision') or 0), old_revision + 1)

    def test_late_classifier_failure_rolls_back_earlier_pages(self):
        expected = self.kinds()
        revision = self.writer.get_meta('name_path_revision')

        class FailingRules(dict):
            def get(self, key, default=None):
                if key == '.latefailure':
                    raise RuntimeError('late synthetic error')
                return super().get(key, default)

        with mock.patch.object(scanner, 'KIND_BY_EXT', FailingRules(scanner.KIND_BY_EXT)):
            with self.assertRaisesRegex(RuntimeError, 'late synthetic error'):
                reclassify_kinds(self.db)
        self.assertEqual(self.kinds(), expected)
        self.assertEqual(self.writer.get_meta('name_path_revision'), revision)
        self.assertGreater(reclassify_kinds(self.db), 0)
