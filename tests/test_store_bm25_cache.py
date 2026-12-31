from __future__ import annotations

import unittest
from unittest import mock

import core.store as store_mod


class _MappedIndex:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class StoreBm25CacheTests(unittest.TestCase):
    def test_clear_resets_state_and_closes_mapped_index(self):
        index = _MappedIndex()
        cache = {
            "key": "db-stamp",
            "index": index,
            "building_fp": (1, 2),
            "fp": (1, 2),
            "stale_fp": (0, 0),
        }
        with mock.patch.object(store_mod, "_BM25", cache), \
             mock.patch.object(store_mod.bm25mod, "SealedSegmentBM25", _MappedIndex):
            store_mod.clear_bm25_cache()

        self.assertIsNone(cache["key"])
        self.assertIsNone(cache["index"])
        self.assertIsNone(cache["building_fp"])
        self.assertIsNone(cache["fp"])
        self.assertIsNone(cache["stale_fp"])
        self.assertTrue(index.closed)


if __name__ == "__main__":
    unittest.main()
