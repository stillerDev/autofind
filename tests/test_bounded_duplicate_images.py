"""Bounded image duplicate aggregation must preserve exact stable report order."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.store import Store, _best_copy


class BoundedDuplicateImagesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'index.db'
        self.writer = Store(self.db, ram_bm25=False)
        self.addCleanup(self.writer.close)
        self.ids = []
        # Unicode casefold collisions, group-count ties, mixed legacy text/BLOB
        # digest spellings, and keep ID outside a short visible-item window.
        for path, size, mtime, digest, kind in (
            ('C:/Downloads/Stra\u00dfe.PNG', 10, 4, b'a', 'image'),
            ('D:/Photos/STRASSE.png', 10, 9, "b'a'", 'image'),
            ('C:/Temp/strasse.PNG', 10, 20, b'a', 'image'),
            ('C:/A/STRASSE.png', 10, 1, b'c', 'image'),
            ('D:/B/Stra\u00dfe.png', 10, 2, b'c', 'image'),
            ('C:/A/Alpha.png', 10, 1, b'e', 'image'),
            ('D:/B/alpha.PNG', 10, 2, b'e', 'image'),
            ('C:/A/STRASSE.PNG', 20, 1, b'a', 'image'),
            ('D:/B/strasse.PNG', 20, 2, b'a', 'image'),
            ('C:/Other/strasse.PNG', 20, 2, b'a', 'text'),
            ('C:/A/unique.png', 20, 2, b'a', 'image'),
        ):
            fid = self.writer.upsert_file(path, size, mtime, '0' * 64, kind)
            self.writer.conn.execute('UPDATE file_rows SET sha256=? WHERE id=?', (digest, fid))
            self.ids.append(fid)
        self.writer.commit()

    def scan(self, reader, mode, limit=30, per_group=500):
        with mock.patch.dict(os.environ, {'AUTOFIND_BOUNDED_DUPLICATE_IMAGES': mode}):
            return reader.duplicate_images(limit, per_group)

    def test_exact_unicode_groups_members_keep_and_negative_limit_compat(self):
        with Store(self.db, readonly=True, ram_bm25=False) as reader:
            for limit in (0, 1, 2, 30, -1):
                for per_group in (0, 1, 2, 500, -1):
                    self.assertEqual(self.scan(reader, '0', limit, per_group),
                                     self.scan(reader, '1', limit, per_group))
            self.assertFalse(reader.conn.in_transaction)
            first = self.scan(reader, '1', 1, 1)[0]
            self.assertEqual(first['items'][0]['file_id'], self.ids[0])
            self.assertEqual(first['keep'], self.ids[1])

    def test_snapshot_and_external_concurrent_delete(self):
        with Store(self.db, readonly=True, ram_bm25=False) as reader:
            expected = self.scan(reader, '0')
            changed = False

            def change(items, prefer_size=False):
                nonlocal changed
                if not changed:
                    changed = True
                    self.writer.conn.execute('DELETE FROM file_rows WHERE id=?', (self.ids[2],))
                    self.writer.commit()
                return _best_copy(items, prefer_size)

            with mock.patch('core.store._best_copy', side_effect=change):
                self.assertEqual(self.scan(reader, '1'), expected)
            self.assertTrue(changed)
            self.assertNotEqual(self.scan(reader, '1'), expected)
            self.assertFalse(reader.conn.in_transaction)
            reader.conn.execute('BEGIN')
            self.scan(reader, '1')
            self.assertTrue(reader.conn.in_transaction)
            reader.conn.rollback()

    def test_wide_key_set_streaming_fallback(self):
        for i in range(420):
            for dir_name in ('A', 'B'):
                self.writer.upsert_file(f'C:/{dir_name}/wide-{i}.png', i, 0, f'{i:064x}', 'image')
        self.writer.commit()
        with Store(self.db, readonly=True, ram_bm25=False) as reader:
            self.assertEqual(self.scan(reader, '0', 500, 1), self.scan(reader, '1', 500, 1))
