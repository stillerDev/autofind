"""Verified BM25 NPZ mmap loads exact arrays and declines unsafe formats."""
from __future__ import annotations

import gc
import os
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import numpy as np

from core.bm25 import InRamBM25, _narrow
from core.bm25_meta import map_bm25_metadata
from core.store import Store, _iter_chunk_texts


def write_meta(path, index, fingerprint, *, compressed=False, wide=False):
    save = np.savez_compressed if compressed else np.savez
    save(path, ids=index.ids.astype(np.int64) if wide else _narrow(index.ids),
         doc_len=index.doc_len, avgdl=np.asarray([index.avgdl]),
         vocab_blob=np.frombuffer(index.vocab_blob, dtype=np.uint8),
         vocab_offsets=_narrow(index.vocab_offsets), indptr=_narrow(index.indptr),
         build_seconds=np.asarray([index.built_in]), fingerprint=np.asarray(fingerprint, dtype=np.int64))


class MappedBM25MetadataTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.addCleanup(gc.collect)
        patcher = mock.patch('core.bm25_meta._MIN_BYTES', 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_exact_arrays_and_readonly_mapping_after_descriptor_close(self):
        index = InRamBM25.build([(1, 'Invoice alpha \u00c9cole'), (2, 'invoice \u6c49\u5b57 shift_carry')])
        fp = (2, 2, 2, 0)
        path = self.root / 'meta.npz'
        write_meta(path, index, fp)
        mapped = map_bm25_metadata(path)
        self.assertIsNotNone(mapped)
        with np.load(path, allow_pickle=False) as baseline:
            for k, arr in mapped.items():
                np.testing.assert_array_equal(arr, baseline[k])
                self.assertFalse(arr.flags.writeable)
        self.assertEqual(bytes(memoryview(mapped['vocab_blob'])), index.vocab_blob)
        del arr, mapped
        gc.collect()
        path.unlink()  # No lingering metadata mapping on Windows.

    def test_crc_damage_compression_wide_dtype_and_changed_file_decline(self):
        index = InRamBM25.build([(1, 'alpha beta gamma delta')])
        fp = (2, 1, 1, 0)
        path = self.root / 'meta.npz'
        write_meta(path, index, fp, compressed=True)
        self.assertIsNone(map_bm25_metadata(path))
        write_meta(path, index, fp, wide=True)
        self.assertIsNone(map_bm25_metadata(path))
        write_meta(path, index, fp)
        with zipfile.ZipFile(path) as archive:
            member = archive.getinfo('vocab_blob.npy')
            end_offset = member.header_offset
        with path.open('r+b') as handle:
            handle.seek(end_offset)
            header = struct.unpack('<4s5H3I2H', handle.read(30))
            start = end_offset + 30 + header[-2] + header[-1]
            handle.seek(start + member.file_size - 1)
            value = handle.read(1)
            handle.seek(-1, 1)
            handle.write(bytes([value[0] ^ 1]))
        self.assertIsNone(map_bm25_metadata(path))
        with np.load(path, allow_pickle=False) as baseline:
            with self.assertRaises(zipfile.BadZipFile):
                baseline['vocab_blob']
        write_meta(path, index, fp)
        with mock.patch('core.bm25_meta._stamp', side_effect=[(1, 1, path.stat().st_size, 1),
                                                            (1, 1, path.stat().st_size, 2)]):
            self.assertIsNone(map_bm25_metadata(path))

    def test_real_store_loader_exact_query_scores_and_legacy_fallback(self):
        with Store(self.root / 'index.db', ram_bm25=False) as store:
            for i, text in enumerate(['invoice alpha \u00c9cole', 'invoice invoice \u6c49\u5b57',
                                      'shift_carry report', 'shift carry report', 'alpha beta']):
                file_id = store.upsert_file(f'C:/Synthetic/{i}.txt', len(text), i, f'{i:064x}', 'text')
                store.replace_chunks(file_id, text)
            store.commit()
            index = InRamBM25.build(_iter_chunk_texts(store.conn))
            fp = store._chunks_fingerprint()
            prefix = store._bm25_sidecar_prefix(fp)
            index.write_memmap_sidecar(prefix)
            path = Path(str(prefix) + '.meta.npz')
            write_meta(path, index, fp)
            with mock.patch.dict(os.environ, {'AUTOFIND_MMAP_BM25_META': '0'}):
                baseline = store._load_bm25_memmap(fp)
            with mock.patch.dict(os.environ, {'AUTOFIND_MMAP_BM25_META': '1'}):
                mapped = store._load_bm25_memmap(fp)
            self.assertIsInstance(mapped.vocab_blob, memoryview)
            for query in ('invoice', 'alpha', '\u6c49\u5b57', '\u00e9cole', 'shift_carry',
                          'shift', 'invoice alpha', 'missing'):
                for allowed in (None, [1, 2, 4]):
                    self.assertEqual(mapped.search(query, 10, allowed_chunks=allowed),
                                     baseline.search(query, 10, allowed_chunks=allowed))
            del mapped, baseline
            gc.collect()
            write_meta(path, index, fp, compressed=True)
            with mock.patch.dict(os.environ, {'AUTOFIND_MMAP_BM25_META': '1'}):
                fallback = store._load_bm25_memmap(fp)
            self.assertIsInstance(fallback.vocab_blob, bytes)
            self.assertEqual(fallback.search('invoice', 10), index.search('invoice', 10))
            del fallback
            gc.collect()
