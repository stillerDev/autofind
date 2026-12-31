"""Packed worker IPC must retain exact normalized Unicode and disk search data."""
from __future__ import annotations

import os
import pickle
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_extract import _extract_batch_job
from core.indexer import run_index
from core.store import Store
from core.store_text_codec import TEXT_BLOCK_CHARS, pack_text, unpack_worker_text


class PackedTextIPCTests(unittest.TestCase):
    def test_roundtrip_and_reject_corruption(self):
        for original in ('', 'ASCII', 'é𐐷汉字😀\n' * (TEXT_BLOCK_CHARS + 1)):
            packed = pack_text(original)
            self.assertEqual(unpack_worker_text(packed), original)
            with self.assertRaises(ValueError):
                unpack_worker_text((bytes(32), *packed[1:]))
            with self.assertRaises(ValueError):
                unpack_worker_text((*packed[:4], packed[4] + b'x'))

    def test_worker_guard_and_pickle_exactness(self):
        rng = random.Random(12)
        high_entropy = ''.join(chr(rng.randrange(32, 127)) for _ in range(33000))
        cases = [('text', 'abc😀' * 15000, True), ('code', 'α' * 45000, True),
                 ('image', 'abc' * 20000, False), ('text', 'small text', False),
                 ('text', high_entropy, False)]
        for kind, original, should_pack in cases:
            payload = {'text': original, 'packed': pack_text(original), 'digest': b'x'}
            jobs = [(1, SimpleNamespace(kind=kind))]
            with (mock.patch('core.index_extract._extract_text_job', return_value=payload),
                  mock.patch('core.index_extract._extract_image_job', return_value=payload)):
                with mock.patch.dict(os.environ, {'AUTOFIND_PACKED_TEXT_IPC': '0'}):
                    baseline = _extract_batch_job(jobs, IndexConfig())[0]
                with mock.patch.dict(os.environ, {'AUTOFIND_PACKED_TEXT_IPC': '1'}):
                    packed = _extract_batch_job(jobs, IndexConfig())[0]
            self.assertEqual(packed.outcome, baseline.outcome)
            if should_pack:
                self.assertNotIn('text', packed)
                self.assertTrue(packed['ipc_packed_text'])
                self.assertEqual(unpack_worker_text(packed['packed']), baseline['text'])
                self.assertLess(len(pickle.dumps(packed)), len(pickle.dumps(baseline)) // 2)
            else:
                self.assertEqual(packed.payload, baseline.payload)

    def test_real_parallel_index_exact_text_chunks_and_vectors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus = root / 'docs'
            corpus.mkdir()
            for i in range(12):
                (corpus / f'{i}.txt').write_text(
                    f'Unique {i} ' + 'Search αβ😀汉字 invoice phrase.\n' * 3500, encoding='utf-8',
                )
            snapshots = []
            for mode in ('0', '1'):
                config = IndexConfig(home=root / f'home-{mode}', ocr_enabled=False, privacy=False)
                config.home.mkdir()
                embedder = HashingEmbedder()
                with (mock.patch.dict(os.environ, {'AUTOFIND_PACKED_TEXT_IPC': mode,
                                                   'AUTOFIND_NO_THREADS': '1',
                                                   'AUTOFIND_THREAD_POOL': '0'}),
                      Store(root / f'{mode}.db', embedder.name, embedder.dim, ram_bm25=False) as store):
                    stats = run_index([corpus], config, store, embedder, workers=2)
                    self.assertEqual((stats.indexed, stats.failed), (12, 0))
                    queries = [
                        'SELECT path,size,sha256,kind,text_hash,doc_date FROM files ORDER BY path',
                        'SELECT f.path,c.ord,c.start,c.len FROM chunks c JOIN files f '
                        'ON f.id=c.file_id ORDER BY f.path,c.ord',
                        'SELECT f.path,v.dim,v.bits FROM file_vectors v JOIN files f '
                        'ON f.id=v.file_id ORDER BY f.path',
                        'SELECT hash,raw_len,block_size,offsets,data FROM file_texts ORDER BY hash',
                    ]
                    snapshots.append([list(map(tuple, store.conn.execute(sql))) for sql in queries])
            self.assertEqual(snapshots[0], snapshots[1])
