"""Membership-backed fusion preserves original duplicate, order and score semantics."""

import random
import struct

from core.search_fusion import fuse_ranked_channels


def _original(ranked, allowed, weights, k):
    scores = {}
    memberships = {}
    for name, files in ranked.items():
        if not files:
            continue
        weight = weights.get(name, 1.0)
        rank = 0
        seen = set()
        for fid in files:
            if fid not in allowed or fid in seen:
                continue
            seen.add(fid)
            rank += 1
            scores[fid] = scores.get(fid, 0.0) + weight / (k + rank)
            memberships.setdefault(fid, []).append(name)
    maximum = sum(weights.get(name, 1.0) / (k + 1) for name, files in ranked.items() if files) or 1.0
    return scores, memberships, maximum


def test_fusion_membership_guard_matches_original_bitwise():
    rng = random.Random(127)
    names = ["bm25", "fuzzy", "vector", "tri", "regex", "symbol", "", "unusual"]
    for _ in range(5000):
        rng.shuffle(names)
        ranked = {
            name: rng.choices(range(-5, 65), k=rng.randrange(0, 120))
            for name in names[:rng.randrange(0, len(names) + 1)]
        }
        allowed = set(rng.choices(range(-8, 70), k=rng.randrange(0, 150)))
        weights = {
            name: rng.choice([0.0, -0.0, 0.1, 0.7, 1.0, -1.0, 2.5])
            for name in ranked if rng.random() < 0.8
        }
        k = rng.randrange(0, 100)
        expected = _original(ranked, allowed, weights, k)
        actual = fuse_ranked_channels(ranked, allowed, weights, k)
        assert list(actual[0]) == list(expected[0])
        assert list(actual[1].items()) == list(expected[1].items())
        assert struct.pack("d", actual[2]) == struct.pack("d", expected[2])
        for fid, score in expected[0].items():
            assert struct.pack("d", actual[0][fid]) == struct.pack("d", score)
