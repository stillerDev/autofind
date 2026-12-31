"""Bounded BM25 contribution tiles retain exact scores and ranking ties."""
from __future__ import annotations

import numpy as np

from core import bm25, vault


def test_tiled_contribution_is_bit_exact_on_sparse_and_dense_postings(monkeypatch):
    rows = [
        (2**33 + i * 7, "common " * (1 + i % 11) + ("shift_carry " if i % 3 else "shifted ")
         + ("\u6c49\u5b57 " if i % 2 else "") + ("rare " if i == 1 else ""))
        for i in range(289)
    ]
    index = bm25.InRamBM25.build(rows)
    monkeypatch.setattr(bm25, "SCORE_TILE_MIN", 24)
    monkeypatch.setattr(bm25, "SCORE_TILE", 19)

    for i in range(len(index.vocab_offsets)-1):
        # Nonzero prior values exercise the per-token maximum, including
        # exact-score ties and untouched rows between sparse postings.
        initial = np.linspace(0, 0.3, len(rows), dtype=np.float32)
        baseline, bounded = initial.copy(), initial.copy()
        monkeypatch.setenv("AUTOFIND_BOUNDED_BM25_SCORE", "0")
        index._score_index(i, baseline)
        monkeypatch.setenv("AUTOFIND_BOUNDED_BM25_SCORE", "1")
        index._score_index(i, bounded)
        assert baseline.tobytes() == bounded.tobytes()

    for query in ("common", "common common", "shift", "shift_carry", "common \u6c49\u5b57",
                  "rare", "miss", ""):
        for scope in (None, [], [i for i, _ in rows[::3]]):
            for limit in (1, 13, 400):
                monkeypatch.setenv("AUTOFIND_BOUNDED_BM25_SCORE", "0")
                expected = index.search(query, limit, allowed_chunks=scope)
                monkeypatch.setenv("AUTOFIND_BOUNDED_BM25_SCORE", "1")
                assert index.search(query, limit, allowed_chunks=scope) == expected


def test_tiled_scoring_with_encrypted_segmented_postings(tmp_path, monkeypatch):
    index = bm25.InRamBM25.build([
        (i+1, "common " * (1 + i % 5) + ("shift_carry " if i % 3 else "shifted "))
        for i in range(95)
    ])
    monkeypatch.setattr(bm25, "SCORE_TILE_MIN", 13)
    monkeypatch.setattr(bm25, "SCORE_TILE", 7)
    index.fingerprint = (95, 95, 1)
    secret = vault.Vault(b"v" * 32)
    path = tmp_path / "sealed"
    bm25.write_sealed_segments(path, index, secret, seg_postings=17)
    reader = bm25.SealedSegmentBM25.open(path, secret)
    assert reader is not None
    try:
        for query in ("common", "shift", "shift_carry", "common shift"):
            for scope in (None, list(range(20, 70))):
                monkeypatch.setenv("AUTOFIND_BOUNDED_BM25_SCORE", "0")
                expected = index.search(query, 20, allowed_chunks=scope)
                monkeypatch.setenv("AUTOFIND_BOUNDED_BM25_SCORE", "1")
                assert reader.search(query, 20, allowed_chunks=scope) == expected
    finally:
        reader.close()
    path.unlink()
