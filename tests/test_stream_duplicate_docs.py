"""Bounded duplicate-document reads retain snapshot, ordering and progress."""
from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.store import Store
from core.store_text_codec import pack_text


class StreamDuplicateDocsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'index.db'
        self.writer = Store(self.db, ram_bm25=False)
        self.addCleanup(self.writer.close)
        head = 'Unicode αβ 😀 汉字 repeated quarterly project invoice schedule. ' * 160
        self.ids = [self.add_file(f'C:/Synthetic/report-{i}.txt', head + str(i), 100.0)
                    for i in range(6)]
        self.add_file('C:/Synthetic/report-image.png', head, 200.0, 'image')
        self.add_file('C:/Synthetic/other.txt', 'short', 150.0)
        self.writer.commit()

    def add_file(self, path, text, mtime, kind='text'):
        digest = hashlib.sha256(text.encode()).hexdigest()
        fid = self.writer.upsert_file(path, len(text), mtime, digest, kind)
        packed = pack_text(text)
        self.writer.conn.execute(
            'INSERT OR IGNORE INTO file_texts(hash,raw_len,block_size,offsets,data) VALUES(?,?,?,?,?)',
            packed,
        )
        self.writer.conn.execute('UPDATE file_rows SET text_hash=? WHERE id=?', (packed[0], fid))
        return fid

    def scan(self, reader, mode, limit, callback=None):
        events = []

        def progress(done, total):
            events.append((done, total))
            if callback:
                callback(done, total)

        with mock.patch.dict(os.environ, {'AUTOFIND_STREAM_DUPLICATE_DOCS': mode}):
            out = reader.duplicate_documents(scan_limit=limit, progress=progress)
        return out, events

    def test_exact_results_and_progress_at_limits_and_ties(self):
        with Store(self.db, readonly=True, ram_bm25=False) as reader:
            for limit in (0, 1, 3, 5, 4000, -1):
                self.assertEqual(self.scan(reader, '0', limit), self.scan(reader, '1', limit))
                self.assertFalse(reader.conn.in_transaction)
            result, events = self.scan(reader, '1', 4000)
            self.assertTrue(result)
            self.assertEqual(events[0], (0, 7))
            self.assertEqual(events[-1], (7, 7))

    def test_concurrent_writer_cannot_change_report_snapshot(self):
        with Store(self.db, readonly=True, ram_bm25=False) as reader:
            expected = self.scan(reader, '0', 4000)

            def change_after_snapshot(done, _total):
                if done == 0:
                    self.writer.conn.execute('DELETE FROM file_rows WHERE id=?', (self.ids[1],))
                    self.writer.commit()

            self.assertEqual(self.scan(reader, '1', 4000, change_after_snapshot), expected)
            self.assertNotEqual(self.scan(reader, '1', 4000), expected)

    def test_callback_failure_and_caller_transaction_ownership(self):
        with Store(self.db, readonly=True, ram_bm25=False) as reader:
            def fail(_done, _total):
                raise RuntimeError('client disconnected')

            with self.assertRaises(RuntimeError):
                self.scan(reader, '1', 4000, fail)
            self.assertFalse(reader.conn.in_transaction)
            reader.conn.execute('BEGIN')
            self.scan(reader, '1', 4000)
            self.assertTrue(reader.conn.in_transaction)
            reader.conn.rollback()
