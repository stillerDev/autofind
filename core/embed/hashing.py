"""Deterministic hashed-feature embedder.

This is the fallback named in the plan ("TF-IDF как базовый уровень"): word
features plus character 4-grams hashed into 384 dimensions, sublinear term
weighting, L2 normalised. It is not semantic, but it is dependency-free,
stable across runs and handles Russian morphology through the char n-grams.
"""

from __future__ import annotations

import os
import re
import zlib
from collections.abc import Iterable

from ..lazynp import np

DIM = 384
TOKEN_RE = re.compile(r"\w+", re.UNICODE)
NGRAM = 4
NGRAM_WEIGHT = 0.35


class HashingEmbedder:
    name = "hashing-384"
    dim = DIM
    # Weight of this channel inside the RRF fusion. Hashed features mostly
    # duplicate what BM25 already does, only worse, so the channel is damped:
    # measured on the 8.4k-file corpus, an equal weight cost ~0.04 MRR.
    rrf_weight = 0.3
    # Not a semantic model: it cannot connect «кофемашина» to an espresso recipe.
    # Callers use this to decide whether a zero-lexical query should fall back to
    # the vector channel at all, or honestly return nothing.
    semantic = False

    def encode_passages(self, texts: Iterable[str], *, deduplicate: bool = False) -> np.ndarray:
        # Materialise first: a generator is always truthy, so `if texts` used to
        # send an empty one into np.vstack([]) and crash the indexing run.
        if deduplicate and type(self) is HashingEmbedder:
            # Exact repeated passages in one large document (logs, repetitive
            # reports) need only one computation, but keep every matrix row
            # and original order for the unchanged floating-point mean. Never
            # retain entries across calls or cache arbitrary large strings.
            cache: dict[str, np.ndarray] = {}
            vectors = []
            grams = (
                _GramCache() if os.environ.get("AUTOFIND_NATIVE_HASHING") != "1" and NGRAM == 4 else None
            )
            for text in texts:
                eligible = type(text) is str and len(text) <= 4096
                vector = cache.get(text) if eligible else None
                if vector is None:
                    if grams is not None and grams.active:
                        vector = self._vector(text, gram_cache=grams)
                    else:
                        vector = self._vector(text)
                    if eligible and len(cache) < 128:
                        cache[text] = vector
                vectors.append(vector)
        else:
            vectors = [self._vector(text) for text in texts]
        if type(self) is HashingEmbedder and len(vectors) == 1 and vectors[0].ndim == 1:
            # The built-in encoder owns each result; one passage already has
            # the correct contiguous float32 row and needs no stacking copy.
            return vectors[0].reshape(1, -1)
        return np.vstack(vectors) if vectors else np.zeros((0, DIM), np.float32)

    def encode_query(self, text: str) -> np.ndarray:
        return self._vector(text)

    def _vector(self, text: str, *, gram_cache: _GramCache | None = None) -> np.ndarray:
        vector = None
        if os.environ.get("AUTOFIND_NATIVE_HASHING") == "1" and (DIM, NGRAM, NGRAM_WEIGHT) == (384, 4, 0.35):
            from .native_hashing import accelerate

            vector = accelerate(text, TOKEN_RE)
        if vector is None:
            vector = np.zeros(DIM, dtype=np.float32)
            features = (
                _cached_features(text, gram_cache)
                if gram_cache is not None and gram_cache.active and NGRAM == 4 else _features(text)
            )
            for feature, weight in features.items():
                digest = zlib.crc32(feature.encode("utf-8"))
                index = digest % DIM
                sign = 1.0 if (digest >> 20) & 1 else -1.0
                vector[index] += sign * weight
        vector = np.sign(vector) * np.log1p(np.abs(vector))
        norm = float(np.linalg.norm(vector))
        if norm > 0:
            vector /= norm
        return vector.astype(np.float32)


class _GramCache:
    """One large document's repeated token slices, never cross-document."""

    def __init__(self) -> None:
        self.grams: dict[str, tuple[str, ...]] = {}
        self.probes = 0
        self.hits = 0
        self.slices = 0
        self.active = True


def _features(text: str) -> dict[str, float]:
    features: dict[str, float] = {}
    for token in TOKEN_RE.findall(text.lower()):
        if len(token) < 2:
            continue
        features[token] = features.get(token, 0.0) + 1.0
        if len(token) >= NGRAM + 1:
            for start in range(len(token) - NGRAM + 1):
                gram = token[start:start + NGRAM]
                features[gram] = features.get(gram, 0.0) + NGRAM_WEIGHT
    return features


def _cached_features(text: str, cache: _GramCache) -> dict[str, float]:
    # The cache only reuses string slices. Keep the token/gram sequence and
    # every floating-point addition in exactly the same order as _features.
    features: dict[str, float] = {}
    for token in TOKEN_RE.findall(text.lower()):
        if len(token) < 2:
            continue
        features[token] = features.get(token, 0.0) + 1.0
        if len(token) < NGRAM + 1:
            continue
        grams = None
        if cache.active and len(token) <= 128:
            grams = cache.grams.get(token)
            count = len(token) - NGRAM + 1
            if grams is None and len(cache.grams) < 512 and cache.slices + count <= 4096:
                grams = tuple(token[start:start + NGRAM] for start in range(count))
                cache.grams[token] = grams
                cache.slices += count
            elif grams is not None and cache.probes < 512:
                cache.hits += 1
            if cache.probes < 512:
                cache.probes += 1
                # Overlapping neighbouring chunks repeat some tokens even in
                # high-entropy text. Require substantial reuse before keeping
                # the cache for the rest of the document.
                if cache.probes == 512 and cache.hits < 128:
                    cache.active = False
                    cache.grams.clear()
                    cache.slices = 0
        if grams is not None:
            for gram in grams:
                features[gram] = features.get(gram, 0.0) + NGRAM_WEIGHT
        else:
            for start in range(len(token) - NGRAM + 1):
                gram = token[start:start + NGRAM]
                features[gram] = features.get(gram, 0.0) + NGRAM_WEIGHT
    return features
