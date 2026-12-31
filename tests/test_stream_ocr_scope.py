"""Streaming OCR matching preserves literal Unicode AND and sealed behavior."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core import vault
from core.store import Store


class StreamOCRScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'index.db'
        self.writer = Store(self.db, ram_bm25=False)
        self.addCleanup(self.writer.close)
        self.addCleanup(vault.install, vault.current())
        vault.install(None)
        self.writer.conn.executemany('INSERT INTO images(path,file_id,ocr_text) VALUES(?,?,?)', [
            ('C:/Synthetic/1.png', 1, 'Invoice \u00c9cole \u6c49\u5b57 100% a_b'),
            ('C:/Synthetic/2.png', 2, 'invoice 100x aZb Stra\u00dfe'),
            ('C:/Synthetic/3.png', 2, 'invoice 100% a_b'),
            ('C:/Synthetic/4.png', 3, 'STRASSE \u6c49\u5b57'),
            ('C:/Synthetic/5.png', 4, ''),
            ('C:/Synthetic/6.png', 5, None),
            ('C:/Synthetic/7.png', None, 'invoice 100% a_b'),
        ])
        self.writer.conn.commit()

    def baseline(self, reader, terms):
        clean = [str(term or '').strip().lower()[:120] for term in terms]
        clean = [term for term in clean if term]
        if not clean:
            return set()
        rows = reader.conn.execute('SELECT file_id,ocr_text FROM images '
                                   'WHERE file_id IS NOT NULL AND ocr_text IS NOT NULL').fetchall()
        return {int(row[0]) for row in rows
                if all(term in (reader._unseal_text(row[1]) or '').lower() for term in clean)}

    def test_exact_unicode_literals_duplicate_file_ids_and_empty_terms(self):
        with Store(self.db, readonly=True, ram_bm25=False) as reader:
            for terms in ([], [''], ['  '], ['Invoice'], ['Invoice', '100%', 'a_b'],
                          ['\u00c9COLE', '\u6c49\u5b57'], ['STRASSE'], ['Stra\u00dfe'], ['missing'],
                          ['A' * 200], ['invoice', ''], ['100%'], ['a_b']):
                self.assertEqual(reader.ocr_scope(terms), self.baseline(reader, terms))
            self.assertEqual(reader.ocr_scope(['100%', 'a_b']), {1, 2})
            self.assertEqual(reader.ocr_scope(['STRASSE']), {3})

    def test_sealed_rows_and_cursor_closed_after_locked_vault(self):
        key = vault.Vault(b'x' * 32)
        self.writer.conn.execute('INSERT INTO images(path,file_id,ocr_text) VALUES(?,?,?)',
                                 ('C:/Synthetic/sealed.png', 10, key.seal('Invoice \u00e9cole 100%'.encode())))
        self.writer.conn.commit()
        with Store(self.db, readonly=True, ram_bm25=False) as reader:
            vault.install(key)
            self.assertEqual(reader.ocr_scope(['Invoice', '\u00c9COLE']), {1, 10})
            self.assertEqual(reader.ocr_scope(['Invoice', '100%']), self.baseline(reader, ['Invoice', '100%']))
            vault.install(None)
            # Keep the exception alive while checking WAL checkpoint: the
            # traceback must not retain an unfinished cursor/read snapshot.
            with self.assertRaises(vault.VaultError) as failed:
                reader.ocr_scope(['missing'])
            self.assertIsNotNone(failed.exception)
            self.writer.conn.execute("UPDATE images SET ocr_text='new' WHERE file_id=1")
            self.writer.conn.commit()
            self.writer.conn.execute('PRAGMA busy_timeout=100')
            checkpoint = self.writer.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
            self.assertEqual(checkpoint[0], 0)
            vault.install(key)
            self.assertEqual(reader.ocr_scope(['new']), {1})
