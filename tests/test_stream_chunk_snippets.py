"""Streaming chunk snippets preserve order, Unicode, missing/legacy and vault behavior."""
from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

from core import vault
from core.store import Store, clear_text_caches
from core.store_text_codec import pack_text


class StreamChunkSnippetsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(vault.install, vault.current())
        self.addCleanup(clear_text_caches)
        vault.install(None)
        self.db = Path(self.tmp.name) / 'index.db'
        self.writer = Store(self.db, ram_bm25=False)
        self.addCleanup(self.writer.close)
        for i in range(260):
            # Some documents share exact content, others span distinct hash
            # batches. Mixed astral characters exercise code-point offsets.
            n = 0 if i < 10 else i
            text = f'Document {n} invoice \U0001f600 \u6c49\u5b57 \u00e9cole ' * 700
            fid = self.writer.upsert_file(f'C:/Synthetic/doc-{i}.txt', len(text), i,
                                          hashlib.sha256(text.encode()).hexdigest(), 'text')
            packed = pack_text(text)
            self.writer.conn.execute('INSERT OR IGNORE INTO file_texts(hash,raw_len,block_size,offsets,data) VALUES(?,?,?,?,?)', packed)
            self.writer.conn.execute('UPDATE file_rows SET text_hash=? WHERE id=?', (packed[0], fid))
            self.writer.conn.execute('INSERT INTO chunks(file_id,ord,start,len) VALUES(?,?,?,?)', (fid, 0, 0, 1200))
            self.writer.conn.execute('INSERT INTO chunks(file_id,ord,start,len) VALUES(?,?,?,?)', (fid, 1, 16000, 1200))
        for kind in ('legacy', 'missing', 'none'):
            fid = self.writer.upsert_file(f'C:/Synthetic/{kind}.txt', 0, 0, '0' * 64, 'text')
            digest = kind.encode() if kind != 'none' else None
            self.writer.conn.execute('UPDATE file_rows SET text_hash=? WHERE id=?', (digest, fid))
            self.writer.conn.execute('INSERT INTO chunks(file_id,ord,start,len) VALUES(?,?,?,?)', (fid, 0, 1, 8))
            if kind == 'legacy':
                text = 'Legacy \u00e9cole \U0001f600 text'
                self.writer.conn.execute('INSERT INTO file_texts(hash,raw_len,block_size,offsets,data) VALUES(?,?,?,?,?)',
                                         (digest, len(text), 0, b'', zlib.compress(text.encode())))
        self.writer.commit()
        self.ids = [int(row[0]) for row in self.writer.conn.execute('SELECT id FROM chunks ORDER BY id DESC')]

    def compare(self, reader, ids, include_text=True):
        with mock.patch.dict(os.environ, {'AUTOFIND_STREAM_CHUNK_SNIPPETS': '0'}):
            expected = reader.chunk_rows(ids, include_text=include_text)
        with mock.patch.dict(os.environ, {'AUTOFIND_STREAM_CHUNK_SNIPPETS': '1'}):
            candidate = reader.chunk_rows(ids, include_text=include_text)
        self.assertEqual(list(candidate.items()), list(expected.items()))
        return candidate

    def test_exact_across_hash_batches_shared_unicode_legacy_missing(self):
        with Store(self.db, readonly=True, ram_bm25=False) as reader:
            out = self.compare(reader, [*self.ids, self.ids[0], 999999])
            self.assertEqual(len(out), len(self.ids))
            self.assertEqual(out[self.ids[0]]['text'], '')
            self.assertEqual(out[self.ids[1]]['text'], '')
            self.assertEqual(out[self.ids[2]]['text'], 'egacy \u00e9c')
            self.assertEqual(self.compare(reader, []), {})
            with mock.patch.object(reader, '_stream_chunk_snippets', side_effect=AssertionError('unexpected text read')):
                self.assertTrue(all('text' not in row for row in self.compare(reader, self.ids, False).values()))

    def test_real_sealed_text_and_cursor_cleanup_after_locked_vault(self):
        key = vault.Vault(b'q' * 32)
        row = self.writer.conn.execute('SELECT hash,data FROM file_texts ORDER BY hash LIMIT 1').fetchone()
        self.writer.conn.execute('UPDATE file_texts SET data=? WHERE hash=?', (key.seal(row[1]), row[0]))
        self.writer.commit()
        with Store(self.db, readonly=True, ram_bm25=False) as reader:
            vault.install(key)
            self.compare(reader, self.ids)
            vault.install(None)
            with mock.patch.dict(os.environ, {'AUTOFIND_STREAM_CHUNK_SNIPPETS': '1'}):
                with self.assertRaises(vault.VaultError) as failed:
                    reader.chunk_rows(self.ids)
            self.assertIsNotNone(failed.exception)
            self.writer.conn.execute('UPDATE file_rows SET mtime=mtime+1 WHERE id=1')
            self.writer.conn.commit()
            self.writer.conn.execute('PRAGMA busy_timeout=100')
            self.assertEqual(self.writer.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0], 0)
            vault.install(key)
            self.compare(reader, self.ids)
