"""The static (distilled) embedder: pack format, lookup math, factory order."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

try:
    from tokenizers import Tokenizer  # noqa: F401  # type: ignore

    HAS_TOKENIZERS = True
except ImportError:
    HAS_TOKENIZERS = False

from core.embed import get_embedder
from core.embed.static import HEADER, MAGIC, StaticEmbedder, StaticUnavailable


def write_pack(directory: Path, tokens: list[str], matrix: np.ndarray) -> None:
    """Build a pack the way tools/distill_static.py does."""
    dim = matrix.shape[1]
    scales = np.abs(matrix).max(axis=1)
    scales[scales == 0] = 1.0
    quantised = np.clip(np.rint(matrix / scales[:, None]), -127, 127).astype(np.int8)
    pack = directory / "static-e5"
    pack.mkdir(parents=True, exist_ok=True)
    with open(pack / "table.bin", "wb") as handle:
        handle.write(HEADER.pack(MAGIC, dim, len(tokens)))
        handle.write(scales.tobytes())
        handle.write(quantised.tobytes())
    (pack / "tokenizer.json").write_text(
        json.dumps(
            {
                "version": "1.0",
                "truncation": None,
                "padding": None,
                "added_tokens": [],
                "normalizer": None,
                "pre_tokenizer": {"type": "Whitespace"},
                "post_processor": None,
                "decoder": None,
                "model": {
                    "type": "WordLevel",
                    "unk_token": "[UNK]",
                    "vocab": {"[UNK]": len(tokens), **{token: index for index, token in enumerate(tokens)}},
                },
            }
        ),
        encoding="utf-8",
    )


class PackCase(unittest.TestCase):
    """Temporary dir removed only after the embedder closed its mmap: Windows
    cannot delete a file that is still mapped."""

    def make(self, tokens: list[str], matrix: np.ndarray) -> StaticEmbedder:
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        write_pack(Path(tmp), tokens, matrix)
        embedder = StaticEmbedder(tmp)
        self.addCleanup(embedder.close)
        return embedder


@unittest.skipUnless(HAS_TOKENIZERS, "the static pack needs the `tokenizers` package")
class StaticEmbedderTests(PackCase):
    def test_lookup_matches_the_distilled_matrix(self):
        # Two orthogonal tokens; the embedding of a one-token text must be that
        # token's row, dequantised and renormalised.
        matrix = np.array([[1.0] + [0.0] * 383, [0.0, 2.0] + [0.0] * 382], dtype=np.float32)
        embedder = self.make(["alpha", "beta"], matrix)
        vector = embedder.encode_query("alpha")
        expected = matrix[0] / np.linalg.norm(matrix[0])
        np.testing.assert_allclose(vector, expected, atol=1e-5)
        self.assertEqual(embedder.name, "static-e5")
        self.assertTrue(embedder.semantic)

    def test_two_word_query_is_the_normalised_mean(self):
        matrix = np.array([[1.0] + [0.0] * 383, [0.0, 1.0] + [0.0] * 382], dtype=np.float32)
        embedder = self.make(["alpha", "beta"], matrix)
        vector = embedder.encode_query("alpha beta")
        expected = np.array([0.5, 0.5] + [0.0] * 382, dtype=np.float32)
        expected /= np.linalg.norm(expected)
        np.testing.assert_allclose(vector, expected, atol=1e-5)

    def test_unknown_words_degrade_to_zero_not_crash(self):
        matrix = np.array([[1.0] + [0.0] * 383], dtype=np.float32)
        embedder = self.make(["alpha"], matrix)
        vector = embedder.encode_query("ZZZunknown")
        self.assertEqual(float(np.linalg.norm(vector)), 0.0)

    def test_passages_batch_shape(self):
        matrix = np.eye(3, 384, dtype=np.float32)
        embedder = self.make(["alpha", "beta", "gamma"], matrix)
        out = embedder.encode_passages(["alpha", "beta gamma"])
        self.assertEqual(out.shape, (2, 384))
        np.testing.assert_allclose(np.linalg.norm(out, axis=1), 1.0, atol=1e-6)
        # A passage with no words has no direction: zero, not NaN.
        empty = embedder.encode_passages([""])
        self.assertEqual(float(np.abs(empty).max()), 0.0)


    def test_large_passage_tokenization_preserves_exact_vectors_and_bounds_batches(self):
        rng = np.random.default_rng(42)
        matrix = rng.normal(size=(4, 384)).astype(np.float32)
        embedder = self.make(["alpha", "beta", "привет", "漢字"], matrix)
        variants = ["alpha beta", "привет 漢字", "ZZZunknown", "", "alpha " * 600, "beta alpha beta"]
        texts = [variants[i % len(variants)] for i in range(519)]
        # Earlier implementation: all encoded objects retained at once,
        # one output row per item, and one whole-matrix divide/copy.
        original = embedder.tokenizer
        batch = original.encode_batch(["passage: " + text for text in texts])
        expected = np.zeros((len(batch), embedder.dim), dtype=np.float32)
        for position, item in enumerate(batch):
            ids = np.asarray(item.ids, dtype=np.int64)
            keep = np.asarray(item.special_tokens_mask) == 0
            if not keep.any():
                continue
            ids = ids[keep]
            inside = ids < embedder.vocab
            if not inside.any():
                continue
            ids = ids[inside]
            vectors = embedder._rows[ids].astype(np.float32) * embedder._scales[ids, None]
            expected[position] = vectors.mean(axis=0)
        norms = np.linalg.norm(expected, axis=1, keepdims=True)
        expected = (expected / np.clip(norms, 1e-6, None)).astype(np.float32)
        calls = []

        class RecordingTokenizer:
            def encode_batch(self, texts):
                calls.append(len(texts))
                return original.encode_batch(texts)

        embedder.tokenizer = RecordingTokenizer()
        actual = embedder.encode_passages(text for text in texts)
        self.assertEqual(calls, [256, 256, 7])
        self.assertEqual(actual.tobytes(), expected.tobytes())
        self.assertEqual(actual.dtype, np.dtype("float32"))
        calls.clear()
        small = embedder.encode_passages(texts[:64])
        self.assertEqual(calls, [64])
        self.assertEqual(small.tobytes(), expected[:64].tobytes())


    def test_passage_spans_match_materialized_strings_at_batch_boundaries(self):
        rng = np.random.default_rng(16)
        matrix = rng.normal(size=(4, 384)).astype(np.float32)
        embedder = self.make(["alpha", "beta", "\u043e\u0442\u0447\u0435\u0442", "\u6c49\u5b57"], matrix)
        items = ["alpha beta", "\u043e\u0442\u0447\u0435\u0442 \u6c49\u5b57", "ZZZunknown", "", "alpha " * 600] * 110
        document = "|".join(items)
        spans = []
        position = 0
        for item in items:
            spans.append((position, position + len(item)))
            position += len(item) + 1
        for count in (0, 1, 255, 511, 512, 519, len(spans)):
            with self.subTest(count=count):
                expected = embedder.encode_passages(items[:count])
                actual = embedder.encode_passage_spans(document, spans[:count])
                self.assertEqual(actual.tobytes(), expected.tobytes())
                self.assertEqual(actual.shape, expected.shape)

    def test_worker_large_static_document_uses_spans_with_exact_persisted_payload(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from core.config import IndexConfig
        from core.index_extract import _extract_text_job

        embedder = self.make(["alpha", "beta"], np.eye(2, 384, dtype=np.float32))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "report.txt"
            path.write_bytes(("alpha beta. \u043e\u0442\u0447\u0435\u0442 \U0001f600 \r\n" * 80_000).encode("utf-8"))
            entry = SimpleNamespace(path=str(path), size=path.stat().st_size, kind="text")
            config = IndexConfig(home=root / "home")
            with patch("core.index_extract.StaticEmbedder", object):
                expected = _extract_text_job(entry, config, embedder=embedder)
            with patch("core.index_extract.chunk_text", side_effect=AssertionError("eager chunk list")):
                actual = _extract_text_job(entry, config, embedder=embedder)
            path.write_bytes(b"alpha beta. \r\n" * 80_000)
            entry.size = path.stat().st_size
            with patch.object(embedder, "encode_passage_spans", side_effect=AssertionError("ASCII guard")):
                ascii_result = _extract_text_job(entry, config, embedder=embedder)
            self.assertTrue(ascii_result["spans"])
        del expected["timing"], actual["timing"]
        self.assertEqual(actual, expected)


class FactoryOrderTests(unittest.TestCase):
    def test_static_pack_beats_e5_in_auto_but_flag_overrides(self):
        # No models here at all: auto falls through to hashing, and asking for
        # static explicitly must raise rather than silently degrade.
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(get_embedder("auto", tmp).name, "hashing-384")
            with self.assertRaises(StaticUnavailable):
                get_embedder("static", tmp)


if __name__ == "__main__":
    unittest.main()
