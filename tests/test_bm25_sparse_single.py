"""Single-term sparse BM25 preserves global arithmetic and legacy top-k ties."""
from unittest.mock import patch

import numpy as np
import pytest

from core import bm25, cjk


def _dense_reference(index, text, limit, allowed_chunks=None):
    tokens = bm25.tokenize(cjk.cjk_bigrams(text))
    scores = np.zeros(len(index.ids), dtype=np.float32)
    token_best = np.zeros(len(index.ids), dtype=np.float32)
    for token in tokens:
        token_best.fill(0.0)
        matches = [i for i in range(len(index.indptr) - 1) if index._term(i).startswith(token)]
        for term in matches[:bm25.MAX_PREFIX_TERMS]:
            index._score_index(term, token_best)
        scores += token_best
    if allowed_chunks is not None:
        hits = np.flatnonzero(scores * np.isin(index.ids, allowed_chunks))
        top = hits[np.lexsort((index.ids[hits], -scores[hits]))[:limit]]
    else:
        hits = np.flatnonzero(scores)
        if not len(hits):
            return []
        take = min(limit, len(hits))
        top = hits[np.argpartition(-scores[hits], take - 1)[:take]]
        top = top[np.argsort(-scores[top])]
    return [(int(index.ids[i]), float(scores[i])) for i in top]


@pytest.fixture(autouse=True)
def lower_sparse_threshold(monkeypatch):
    # Exercise the large-corpus branch on a compact unit-test corpus.
    monkeypatch.setattr(bm25, "_SPARSE_SINGLE_MIN_ROWS", 4096)


@pytest.fixture(scope="module")
def index():
    rows = []
    for i in range(7000):
        text = f"invoice project common{i % 70}"
        if i % 7 == 0:
            text += " invoice invoice"
        if i % 53 == 0:
            text += " rareterm"
        if i % 11 == 0:
            text += " alpha alphabet"
        if i % 13 == 0:
            text += " \u043e\u0442\u0447\u0435\u0442"
        rows.append((i * 3 + 1, text))
    return bm25.InRamBM25.build(rows)


@pytest.mark.parametrize("query", ["rareterm", "common12", "invoice", "alpha", "common",
                                   "\u043e\u0442\u0447\u0435\u0442", "missing", "invoice project"])
def test_single_sparse_and_dense_exact_legacy_scores(index, query):
    for limit in (1, 25, 50, 300):
        for scope in (None, [], list(range(1, 5000, 3)), [1, 4, 7, 10]):
            assert index.search(query, limit, allowed_chunks=scope) == _dense_reference(index, query, limit, scope)


def test_sparse_path_does_not_allocate_dense_scorer_for_rare_term(index):
    expected = _dense_reference(index, "rareterm", 20)
    with patch.object(bm25.InRamBM25, "_score_index", side_effect=AssertionError("dense scorer")):
        assert index.search("rareterm", 20) == expected
        assert index.search("missing", 20) == []
    assert index._single_sparse_term("invoice", 20, None) is None
    assert index._single_sparse_term("alpha", 20, None) is None


def test_sparse_malformed_nonfinite_and_nonmonotonic_posting_fallback(index):
    pos = index._exact_positions("rareterm")
    assert pos is not None and len(pos) > 2
    orig = float(index.doc_len[pos[0]])
    try:
        index.doc_len[pos[0]] = float("nan")
        assert index._single_sparse_term("rareterm", 20, None) is None
    finally:
        index.doc_len[pos[0]] = orig
    first = int(pos[0])
    try:
        pos[0] = pos[1]
        assert index._single_sparse_term("rareterm", 20, None) is None
    finally:
        pos[0] = first
