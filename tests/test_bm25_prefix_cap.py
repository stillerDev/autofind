"""Regression: capped prefix scans must not visit discarded vocabulary tails."""
from unittest.mock import patch

import numpy as np

from core.bm25 import MAX_PREFIX_TERMS, InRamBM25


def test_prefix_cap_exact_ranking_and_bounded_vocabulary_scan():
    n = 4000
    rows = [(i + 1, (f"prefix{i:05d} " * (1 + i % 7)) + ("other " * (i % 5)))
            for i in range(n)]
    index = InRamBM25.build(rows)
    expected_scores = np.zeros(n, dtype=np.float32)
    # The historical policy scores exactly the first 200 vocabulary terms.
    term_indices = [i for i in range(len(index.vocab_offsets)-1)
                    if index._term(i).startswith("prefix")][:MAX_PREFIX_TERMS]
    for i in term_indices:
        index._score_index(i, expected_scores)
    hits = np.flatnonzero(expected_scores)
    take = min(50, len(hits))
    top = hits[np.argpartition(-expected_scores[hits], take-1)[:take]]
    top = top[np.argsort(-expected_scores[top])]
    expected = [(int(index.ids[i]), float(expected_scores[i])) for i in top]
    visits = 0
    original = InRamBM25._term

    def counted(self, index):
        nonlocal visits
        visits += 1
        return original(self, index)

    with patch.object(InRamBM25, "_term", counted):
        actual = index.search("prefix", 50)
    assert actual == expected
    assert visits < MAX_PREFIX_TERMS + 32, visits
    assert len(index.search("prefix", 1000)) == MAX_PREFIX_TERMS
    assert len(index.search("prefix03999", 10)) == 1
