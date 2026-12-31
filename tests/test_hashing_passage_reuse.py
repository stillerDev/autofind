"""Per-document exact-passage caching preserves all vector rows and scope."""
from __future__ import annotations

from unittest.mock import patch

import numpy as np
import pytest

from core.embed.hashing import HashingEmbedder


@pytest.mark.parametrize("native", ["0", "1"])
def test_repeated_passage_matrix_is_bit_exact(monkeypatch, native):
    monkeypatch.setenv("AUTOFIND_NATIVE_HASHING", native)
    encoder = HashingEmbedder()
    texts = ["Invoice sample 123", "Привет 中文😀", "", "one two", "ONE two", "a"] * 90
    expected = encoder.encode_passages(texts)
    with patch.object(encoder, "_vector", wraps=encoder._vector) as compute:
        actual = encoder.encode_passages(iter(texts), deduplicate=True)
        assert compute.call_count == len(set(texts))
    assert actual.shape == expected.shape
    assert actual.tobytes() == expected.tobytes()
    assert actual.mean(axis=0).tobytes() == expected.mean(axis=0).tobytes()
    assert encoder.encode_passages(iter(()), deduplicate=True).shape == (0, 384)


def test_cache_is_bounded_and_not_retained_between_calls():
    encoder = HashingEmbedder()
    unique = [f"unique passage {i:03}" for i in range(130)]
    oversize = "sample token " * 400
    texts = [*unique, unique[0], unique[127], unique[128], unique[129], oversize, oversize]
    with patch.object(encoder, "_vector", wraps=encoder._vector) as compute:
        result = encoder.encode_passages(texts, deduplicate=True)
        assert compute.call_count == 134  # 2 cache misses beyond capacity and 2 oversize rows
        encoder.encode_passages([unique[0], unique[0]], deduplicate=True)
        assert compute.call_count == 135  # no cache survives the previous call
    assert result.tobytes() == encoder.encode_passages(texts).tobytes()


def test_custom_encoder_is_not_assumed_deterministic():
    class CustomEncoder(HashingEmbedder):
        def __init__(self):
            self.calls = 0

        def _vector(self, text):
            self.calls += 1
            return np.full(384, self.calls, dtype=np.float32)

    custom = CustomEncoder()
    result = custom.encode_passages(["same", "same"], deduplicate=True)
    assert custom.calls == 2
    assert result[0, 0] == 1 and result[1, 0] == 2


@pytest.mark.parametrize("native", ["0", "1"])
def test_single_passage_prepared_vector_matches_original_stack_and_mean(monkeypatch, native):
    import hashlib
    import random
    from types import SimpleNamespace

    from core.config import IndexConfig
    from core.filevec import mean_pool
    from core.index_extract import _extract_text_job

    monkeypatch.setenv("AUTOFIND_NATIVE_HASHING", native)
    encoder = HashingEmbedder()
    rng = random.Random(44)
    texts = ["a", "!", "\U0001f600", "alpha alpha", "\u0410\u0411\u0412", "\u4e2d\u6587"]
    alphabet = "abcABC123_ \u0401\u0410\u0411\u4e2d\u6587\U0001f600.!?"
    texts += ["".join(rng.choices(alphabet, k=200)) for _ in range(150)]
    for text in texts:
        text = text.strip()
        original = np.vstack([encoder._vector(text)])
        expected = mean_pool(original).astype(np.float32).tobytes()
        actual = encoder.encode_passages([text])
        assert actual.shape == original.shape
        assert actual.tobytes() == original.tobytes()
        assert actual[0].tobytes() == expected
        digest = hashlib.sha256(text.encode()).digest()
        entry = SimpleNamespace(path="notes.txt", size=len(text.encode()), kind="text")
        with patch("core.index_extract._native_reader", return_value=lambda *_, result=(text, digest): result):
            prepared = _extract_text_job(entry, IndexConfig(), embedder=encoder)
        assert prepared["vector"] == expected
