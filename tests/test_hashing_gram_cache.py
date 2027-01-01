"""Per-document token slice reuse keeps exact features and float vectors."""
from __future__ import annotations

import random
import string
from unittest.mock import patch

from core.embed import hashing


def test_exact_features_and_vectors_for_varied_vocabulary(monkeypatch):
    monkeypatch.setenv("AUTOFIND_NATIVE_HASHING", "0")
    rng = random.Random(75)
    vocab = ["invoice", "sample", "account", "transaction", "report", "evidence",
             "\u0410\u0411\u0432\u0413\u0414", "\u4e2d\u6587\u5b57\u6bb5\u6d4b\u8bd5", "AbCdEf_123", "X" * 140]
    texts = [" ".join(rng.choices(vocab, k=70)) + str(i) for i in range(120)]
    cache = hashing._GramCache()
    for text in texts:
        assert list(hashing._cached_features(text, cache).items()) == list(hashing._features(text).items())
    assert cache.active and len(cache.grams) <= 512
    encoder = hashing.HashingEmbedder()
    expected = encoder.encode_passages(texts)
    result = encoder.encode_passages(iter(texts), deduplicate=True)
    assert result.tobytes() == expected.tobytes()
    assert result.mean(axis=0).tobytes() == expected.mean(axis=0).tobytes()


def test_unique_tokens_disable_cache_and_overlap_does_not_admit():
    rng = random.Random(76)
    words = ["".join(rng.choices(string.ascii_lowercase, k=12)) for _ in range(700)]
    cache = hashing._GramCache()
    for start in range(0, 620, 80):
        # Adjacent passages share ten of ninety words, not meaningful reuse.
        text = " ".join(words[start:start + 90])
        assert list(hashing._cached_features(text, cache).items()) == list(hashing._features(text).items())
    assert not cache.active and not cache.grams


def test_cache_capacity_and_no_reuse_across_calls(monkeypatch):
    monkeypatch.setenv("AUTOFIND_NATIVE_HASHING", "0")
    encoder = hashing.HashingEmbedder()
    cache = hashing._GramCache()
    hashing._cached_features("sample report " * 300, cache)
    assert cache.active
    hashing._cached_features(" ".join(f"sample{i:04}" for i in range(700)), cache)
    assert len(cache.grams) == 512
    with patch.object(hashing, "_GramCache", wraps=hashing._GramCache) as create:
        encoder.encode_passages(["sample report"], deduplicate=True)
        encoder.encode_passages(["sample report"], deduplicate=True)
        assert create.call_count == 2
    monkeypatch.setenv("AUTOFIND_NATIVE_HASHING", "1")
    with patch.object(hashing, "_GramCache", side_effect=AssertionError("native path")):
        encoder.encode_passages(["sample report"], deduplicate=True)
