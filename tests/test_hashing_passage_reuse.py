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
