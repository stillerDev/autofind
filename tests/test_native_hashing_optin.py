"""Exact-vector parity for optional native hashing-384."""

from __future__ import annotations

import os
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.embed import native_hashing
from core.embed.hashing import TOKEN_RE, HashingEmbedder
from core.filevec import mean_pool, to_bits


def passages(seed=6192, count=500):
    rng = random.Random(seed)
    terms = [
        "invoice",
        "alphabet",
        "aaaaaa",
        "foo_bar",
        "a",
        "Abcd",
        "dashes-words",
        "\u0434\u043e\u043a\u0443\u043c\u0435\u043d\u0442",
        "\u041f\u0420\u0418\u0412\u0415\u0422",
        "\u62a5\u544a\u6587\u6863\u6d4b\u8bd5",
        "\u0130stanbul",
        "\u03a3\u03c3\u03c2",
        "caf\u00e9",
        "cafe\u0301",
        "\u00df\u00df\u00df\u00df\u00df",
        "\u0661\u0662\u0663\u0664\u0665",
        "\U0001f600",
        "\u200d",
        "snake_case_123456",
        "\u00b2\u00b3\u00b2\u00b3\u00b2",
        "\ud800",
    ]
    fixed = [
        "",
        "a",
        "a b c",
        "  -- !",
        "word WORD WoRd",
        "a" * 5000,
        "abcde " * 1000,
        "\u0430\u0431\u0432\u0433\u0434 " * 500,
        "sample0 sample1 sample2 " * 200,
        "\u0130stanbul_\u62a5\u544a\u6587\u6863" * 100,
    ]
    return fixed + [" ".join(rng.choices(terms, k=rng.randint(0, 100))) for _ in range(count)]


class NativeHashingTests(unittest.TestCase):
    def test_default_does_not_call_native(self):
        with (
            patch.dict(os.environ, {"AUTOFIND_NATIVE_HASHING": "0"}),
            patch.object(
                native_hashing, "accelerate", side_effect=AssertionError("disabled native called")
            ),
        ):
            self.assertEqual(HashingEmbedder().encode_query("hello world").shape, (384,))

    def test_missing_dll_falls_back(self):
        embed = HashingEmbedder()
        text = "hello world \u041f\u0440\u0438\u0432\u0435\u0442"
        with patch.dict(os.environ, {"AUTOFIND_NATIVE_HASHING": "0"}):
            base = embed.encode_query(text)
        with (
            patch.dict(os.environ, {"AUTOFIND_NATIVE_HASHING": "1"}),
            patch.object(native_hashing, "_load", return_value=None),
        ):
            self.assertEqual(base.tobytes(), embed.encode_query(text).tobytes())

    def test_bad_checksum_declines(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "af_hashing.dll").write_bytes(b"wrong DLL")
            (root / "af_hashing.sha256").write_text("0" * 64, encoding="ascii")
            native_hashing._load.cache_clear()
            try:
                with patch.object(native_hashing, "_DLL_DIR", root):
                    self.assertIsNone(native_hashing._load())
            finally:
                native_hashing._load.cache_clear()

    def test_exact_unicode_float32_and_bitpack(self):
        if native_hashing._load() is None:
            self.skipTest("optional native DLL unavailable")
        texts = passages()
        embed = HashingEmbedder()
        self.assertTrue(
            all(native_hashing.accelerate(text, TOKEN_RE) is not None for text in texts)
        )
        with patch.dict(os.environ, {"AUTOFIND_NATIVE_HASHING": "0"}):
            baseline = embed.encode_passages(iter(texts))
        with (
            patch.dict(os.environ, {"AUTOFIND_NATIVE_HASHING": "1"}),
            patch.object(native_hashing, "accelerate", wraps=native_hashing.accelerate) as acc,
        ):
            result = embed.encode_passages(iter(texts))
            self.assertEqual(acc.call_count, len(texts))
            self.assertEqual(embed.encode_passages(iter([])).shape, (0, 384))
        self.assertEqual(baseline.tobytes(), result.tobytes())
        self.assertEqual(to_bits(mean_pool(baseline)), to_bits(mean_pool(result)))
        self.assertEqual([to_bits(v) for v in baseline], [to_bits(v) for v in result])
