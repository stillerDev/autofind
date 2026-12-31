"""Bounded prefix batching preserves independent per-term global BM25 arithmetic."""
from unittest.mock import patch

import numpy as np
import pytest

from core import bm25


@pytest.fixture(autouse=True)
def default_batch_mode(monkeypatch):
    # Exercise the batch path even when the caller runs the RAM profile.
    # The explicit bounded-mode test below overrides this fixture.
    monkeypatch.setenv("AUTOFIND_BOUNDED_BM25_SCORE", "0")


@pytest.fixture(scope="module")
def index():
    rows = []
    for i in range(6000):
        terms = ["invoice", "project"]
        for j in range(70):
            if (i * 13 + j) % (j + 5) == 0:
                terms.extend([f"prefix{j:03}"] * (1 + (i + j) % 4))
        for j in range(8):
            if (i + j) % 7 == 0:
                terms.append(f"rare{j:02}")
        rows.append((i*3+1, " ".join(terms)))
    return bm25.InRamBM25.build(rows)


@pytest.mark.parametrize("query", ["prefix", "prefix0", "rare", "prefix rare", "invoice", "missing"])
def test_batched_prefix_scores_match_individual_terms(index, query):
    for limit in (1, 25, 50, 300):
        for scope in (None, [], list(range(1, 3000, 3)), [1, 4, 7, 10]):
            with patch.object(bm25.InRamBM25, "_score_prefix_batch", return_value=False):
                expected = index.search(query, limit, allowed_chunks=scope)
            assert index.search(query, limit, allowed_chunks=scope) == expected


def test_prefix_batch_is_exact_with_skewed_frequencies_and_ties(index):
    terms = [i for i in range(len(index.indptr)-1) if index._term(i).startswith("prefix")]
    lo, hi = terms[0], terms[-1] + 1
    expected = np.zeros(len(index.ids), dtype=np.float32)
    for term in range(lo, hi):
        index._score_index(term, expected)
    actual = np.zeros(len(index.ids), dtype=np.float32)
    assert index._score_prefix_batch(lo, hi, actual)
    assert actual.tobytes() == expected.tobytes()


def test_prefix_batch_declines_duplicate_or_nonfinite_postings(index):
    terms = [i for i in range(len(index.indptr)-1) if index._term(i).startswith("prefix")]
    lo, hi = terms[0], terms[-1] + 1
    pos = index._exact_positions("prefix000")
    assert pos is not None and len(pos) > 2
    scores = np.zeros(len(index.ids), dtype=np.float32)
    first = int(pos[0])
    try:
        pos[0] = pos[1]
        assert not index._score_prefix_batch(lo, hi, scores)
        assert not scores.any()
    finally:
        pos[0] = first
    original = float(index.doc_len[first])
    try:
        index.doc_len[first] = float("nan")
        assert not index._score_prefix_batch(lo, hi, scores)
        assert not scores.any()
    finally:
        index.doc_len[first] = original

def test_explicit_bounded_score_mode_keeps_individual_postings(index, monkeypatch):
    monkeypatch.setenv("AUTOFIND_BOUNDED_BM25_SCORE", "1")
    terms = [i for i in range(len(index.indptr)-1) if index._term(i).startswith("prefix")]
    assert not index._score_prefix_batch(terms[0], terms[-1] + 1,
                                         np.zeros(len(index.ids), dtype=np.float32))
