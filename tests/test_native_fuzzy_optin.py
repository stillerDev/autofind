"""Regression tests for the optional Rust fuzzy name kernel."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from core import native_fuzzy
from core.nameindex import NameIndex
from core.store import char_mask


def fixture():
    n = 1200
    names = [f"annual_report_{i:05d}.txt" if i % 2 else
             f"\u0434\u043e\u043a\u0443\u043c\u0435\u043d\u0442_\u043e\u0442\u0447\u0435\u0442_{i:05d}.txt" for i in range(n)]
    return NameIndex(np.arange(n, dtype=np.int64),
                     np.array([char_mask(s) for s in names], dtype=np.int64), names, names,
                     [f"C:/synthetic/{s}" for s in names], ["text"] * n,
                     np.ones(n, dtype=np.int64), np.arange(n, dtype=np.float64))


class NativeFuzzyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.idx = fixture()

    def test_default_does_not_call_native(self):
        with patch.dict(os.environ, {"AUTOFIND_NATIVE_FUZZY": "0"}), \
                patch.object(native_fuzzy, "rank_candidates", side_effect=AssertionError("disabled native called")):
            self.assertTrue(self.idx.search("rpr", 20))

    def test_missing_dll_falls_back_to_baseline(self):
        with patch.dict(os.environ, {"AUTOFIND_NATIVE_FUZZY": "0"}):
            expected = self.idx.search("rpr", 20)
        with patch.dict(os.environ, {"AUTOFIND_NATIVE_FUZZY": "1"}), \
                patch.object(native_fuzzy, "_load_rank", return_value=None):
            self.assertEqual(self.idx.search("rpr", 20), expected)

    def test_hash_mismatch_declines_dll(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "af_fuzzy.dll").write_bytes(b"not a DLL")
            (directory / "af_fuzzy.sha256").write_text("0" * 64, encoding="ascii")
            native_fuzzy._load_rank.cache_clear()
            try:
                with patch.object(native_fuzzy, "_DLL_DIR", directory):
                    self.assertIsNone(native_fuzzy._load_rank())
            finally:
                native_fuzzy._load_rank.cache_clear()

    def test_opt_in_matches_full_search_and_calls_native(self):
        if native_fuzzy._load_rank() is None:
            self.skipTest("optional Windows DLL not installed")
        queries = ("rpr", "a", "\u0434\u043a\u043c", "\u043e", "annual report", "report", "zzxx")
        count = 0
        for query in queries:
            for limit in (1, 5, 20, 50):
                with patch.dict(os.environ, {"AUTOFIND_NATIVE_FUZZY": "0"}):
                    expected = self.idx.search(query, limit)
                with patch.dict(os.environ, {"AUTOFIND_NATIVE_FUZZY": "1"}), \
                        patch.object(native_fuzzy, "rank_candidates", wraps=native_fuzzy.rank_candidates) as rank:
                    actual = self.idx.search(query, limit)
                    count += rank.call_count
                self.assertEqual([x[0] for x in actual], [x[0] for x in expected])
                for (_, score), (_, baseline) in zip(actual, expected):
                    self.assertAlmostEqual(score, baseline, places=10)
        self.assertGreater(count, 0, "the opt-in must actually run the DLL")
