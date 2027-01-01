"""Single-byte scores and dense stable top-k retain exact old semantics."""
from unittest.mock import patch

import numpy as np

from core import nameindex as n


def make_index(names):
    count = len(names)
    return n.NameIndex(
        np.arange(count, 0, -1, dtype=np.int64), np.zeros(count, dtype=np.int64),
        names, [name.lower() for name in names], names, ["text"] * count,
        np.ones(count, dtype=np.int64), np.arange(count, dtype=np.float64),
    )


def test_single_byte_legacy_literal_arithmetic_and_survivor_order():
    names = [
        "abc", "A-b", "\u00e9a", "\u043e\u0442\u0447\u0435\u0442-a", "",
        "a\x00b", "(a", "_a", ".a", " a", "\ud800a", "BBB",
        "a-a-a", "x1", "1x", "z",
    ] * 30
    index = make_index(names)
    rng = np.random.default_rng(42)
    positions = rng.permutation(len(names)).astype(np.int64)
    positions = np.concatenate((positions, positions[:15]))
    # No reliance on bloom completeness: the canonical greedy search can
    # reject nominated names that don't actually contain the character.
    for needle in ("a", "b", "1", "_", "(", ".", "z", "q", " "):
        expected_ids = []
        expected_scores = []
        byte = needle.encode("ascii")
        for p in positions:
            name = names[int(p)].lower()
            raw = name.encode("utf-8", "surrogatepass")
            offset = raw.find(byte)
            if offset < 0:
                continue
            score = np.float64(120.0)
            score += np.float64(40.0 if offset == 0 else 0.0)
            score += np.float64(20.0 if offset and raw[offset - 1] in n.BOUNDARY_CHARS else 0.0)
            # Original NumPy one-byte path divides 30 directly in float64.
            score += np.float64(30.0) / np.float64(max(len(name), 1))
            expected_ids.append(p)
            expected_scores.append(score)
        selected, scores = index._vectorised_scores(needle, positions)
        np.testing.assert_array_equal(selected, np.asarray(expected_ids, dtype=np.int64))
        np.testing.assert_array_equal(
            scores.view(np.uint64), np.asarray(expected_scores, dtype=np.float64).view(np.uint64),
        )


def test_dense_single_byte_topk_preserves_stable_cutoff_ties(monkeypatch):
    monkeypatch.setenv("AUTOFIND_NATIVE_FUZZY", "0")
    count = 6000
    index = make_index(["a-name"] * count)
    rng = np.random.default_rng(17)
    positions = rng.permutation(count).astype(np.int64)
    scores = np.full(count, 150.25, dtype=np.float64)
    scores[::100] = 170.5
    scores[::29] = 160.75
    # Every boundary tie must retain the earliest original candidate,
    # even with descending file IDs and shuffled candidate positions.
    for needle in ("a", "ab"):
        for limit in (1, 50, 200, 1000, count):
            expected_order = np.argsort(-scores, kind="stable")[:limit]
            expected = [(int(index.ids[positions[i]]), float(scores[i])) for i in expected_order]
            with (
                patch.object(n.NameIndex, "_candidates", return_value=positions),
                patch.object(n.NameIndex, "_vectorised_scores", return_value=(positions, scores)),
            ):
                assert index._subsequence(needle, limit) == expected
