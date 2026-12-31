"""Bounded vault maintenance preserves real encryption, state and rollback."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import vault
from core.store import Store, clear_bm25_cache


class BoundedVaultMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(vault.install, vault.current())
        self.addCleanup(clear_bm25_cache)
        vault.install(vault.Vault(b'v' * 32))
        self.db = Path(self.tmp.name) / 'index.db'
        self.store = Store(self.db, ram_bm25=False)
        self.addCleanup(self.store.close)
        for i in range(270):
            fid = self.store.upsert_file(f'C:/Synthetic/document-{i}.txt', 100, i, f'{i:064x}', 'text')
            self.store.replace_chunks(fid, f'Invoice unique report {i} \u00c9cole \u6c49\u5b57 ' * 8)
            self.store.conn.execute('INSERT INTO images(path,file_id,ocr_text,thumb,ocr_boxes) VALUES(?,?,?,?,?)',
                                    (f'C:/Synthetic/image-{i}.png', fid, f'AFS1 literal OCR {i} \u00e9',
                                     bytes([i % 256]) * 128, '{"lines":[]}'))
            self.store.conn.execute('INSERT INTO symbols(file_id,name,lowered,kind,line,text) VALUES(?,?,?,?,?,?)',
                                    (fid, 'foo', 'foo', 'function', 1, f'def foo{i}(): pass'))
        self.store.commit()

    def snapshot(self):
        queries = ('SELECT hash,raw_len,block_size,offsets,data FROM file_texts ORDER BY hash',
                   'SELECT path,file_id,ocr_text,thumb,ocr_boxes FROM images ORDER BY id',
                   'SELECT id,file_id,name,lowered,kind,line,text FROM symbols ORDER BY id')
        return [list(map(tuple, self.store.conn.execute(sql))) for sql in queries]

    def resources(self):
        return tuple(self.store.conn.execute(f'PRAGMA {pragma}').fetchone()[0]
                     for pragma in ('mmap_size', 'cache_size'))

    def test_roundtrip_no_plaintext_postings_and_resource_restore(self):
        before = self.snapshot()
        resources = self.resources()
        events = []
        with mock.patch.dict(os.environ, {'AUTOFIND_BOUNDED_VAULT_MAINTENANCE': '1'}):
            self.store.seal_index(progress=lambda *args: events.append(args))
            self.assertEqual(self.resources(), resources)
            self.assertEqual(self.store.get_meta('sealed'), '1')
            self.assertFalse(self.store.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name IN ('chunks_fts','chunks_vocab')"
            ).fetchone())
            encrypted = self.snapshot()
            self.assertTrue(all(vault.Vault.is_sealed(row[-1]) for row in encrypted[0]))
            self.assertTrue(all(all(vault.Vault.is_sealed(value) for value in row[-3:]) for row in encrypted[1]))
            self.assertTrue(all(vault.Vault.is_sealed(row[-1]) for row in encrypted[2]))
            self.assertEqual(events[-1], (811, 811, 'reseal'))
            events.clear()
            self.store.unseal_index(progress=lambda *args: events.append(args))
            self.assertEqual(events[-1], (811, 811, 'fts'))
            self.assertEqual(self.resources(), resources)
            self.assertEqual(self.store.get_meta('sealed'), '0')
            self.assertEqual(self.snapshot(), before)
            self.assertTrue(self.store.bm25('invoice', 5))

    def test_late_progress_failure_rolls_back_owned_write_and_restores_pragmas(self):
        before = self.snapshot()
        resources = self.resources()
        before_mode = self.store.get_meta('sealed')

        def fail(done, _total, stage):
            if stage == 'seal' and done == 260:
                raise RuntimeError('synthetic progress failure')

        with mock.patch.dict(os.environ, {'AUTOFIND_BOUNDED_VAULT_MAINTENANCE': '1'}):
            with self.assertRaisesRegex(RuntimeError, 'synthetic progress failure'):
                self.store.seal_index(progress=fail)
            self.assertFalse(self.store.conn.in_transaction)
            self.assertEqual(self.resources(), resources)
            self.assertEqual(self.store.get_meta('sealed'), before_mode)
            self.assertEqual(self.snapshot(), before)
            self.store.seal_index()
            self.store.unseal_index()
            self.assertEqual(self.snapshot(), before)
