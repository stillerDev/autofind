"""Exact scope-local score parity, including the legacy global compound gate."""

import struct
from unittest.mock import Mock, patch

import numpy as np
import pytest

from core import bm25, bm25_scoped, cjk, search_candidates
from core import native_bm25_scope as native


def _available():
    if native._load() is None:
        pytest.skip("optional checksummed scoped BM25 Windows DLL unavailable")


@pytest.fixture(scope="module")
def ranker():
    n = 16640
    rng = np.random.default_rng(42)
    # Reindexing can make chunk IDs nonmonotone in file/ordinal row order.
    ids = rng.permutation(n) + 2**33
    ids[3] = ids[4]  # duplicate legacy IDs cannot reorder ties
    rows = []
    for i, ident in enumerate(ids.tolist()):
        text = (
            "report отчёт 中文报告 shift_carry "
            + "report " * (i % 4)
            + f"pfx{i % 301:03d} "
            + ("alpha_beta " if i % 2 else "gamma_delta ")
            + ("only_one " if i % 3 else "also_two ")
        )
        if i == n - 1:
            text += "only_one also_two "
        rows.append((ident, text))
    return bm25.InRamBM25.build(rows)


def _bits(hits):
    return [(fid, struct.pack("<d", score)) for fid, score in hits]


def _plan(index, text, limit, ids):
    return bm25_scoped.search(index, bm25.tokenize(cjk.cjk_bigrams(text)), limit, ids)


def test_native_scope_exact_rank_and_prefix_cap(ranker):
    _available()
    ids = ranker.ids[:128].tolist()
    variants = (
        "report",
        "report report",
        "отчёт",
        "中文报告",
        "shift_carry report",
        "pfx",
        "pfx pfx report",
        "alpha_beta gamma_delta",
        "only_one also_two",
        "absent",
    )
    for query in variants:
        for scope in (ids[:8], ids, [*ranker.ids[501:591].tolist(), ids[0], ids[0]]):
            for limit in (1, 17, 200):
                expected = ranker.search(query, limit, allowed_chunks=scope, allow_native=True)
                actual = _plan(ranker, query, limit, scope)
                assert actual is not None, query
                assert _bits(actual) == _bits(expected), (query, scope, limit)
                assert (
                    ranker.search(
                        query,
                        limit,
                        allowed_chunks=scope,
                        allow_native=True,
                        allow_native_scope=True,
                    )
                    == expected
                )


def test_compound_global_existence_outside_scope_matters(ranker):
    _available()
    ids = ranker.ids[:32].tolist()
    # Disjoint compounds globally: legacy performs NO compound filter.
    assert _plan(ranker, "alpha_beta gamma_delta", 50, ids)
    # A global witness is deliberately outside this scope. Legacy filters
    # every scoped row even if it matches individual words/compound pieces.
    assert _plan(ranker, "only_one also_two", 50, ids) == []
    assert ranker.search("only_one also_two", 50, allowed_chunks=ids) == []
    # With the global witness admitted, its exact score wins.
    witness = int(ranker.ids[-1])
    assert _plan(ranker, "only_one also_two", 50, [*ids, witness]) == ranker.search(
        "only_one also_two", 50, allowed_chunks=[*ids, witness]
    )
    assert _plan(ranker, "only_one also_two", 50, [witness])[0][0] == witness


def test_no_corpus_sized_score_arrays_in_scoped_plan(ranker):
    _available()
    original = np.zeros
    calls = []

    def bounded(size, *args, **kwargs):
        calls.append(size)
        assert isinstance(size, int) and size <= 512
        return original(size, *args, **kwargs)

    with patch.object(np, "zeros", side_effect=bounded):
        assert _plan(ranker, "report shift_carry", 17, ranker.ids[:128].tolist())
    assert calls


def test_unsupported_and_damaged_inputs_decline(ranker):
    _available()
    ids = ranker.ids[:8].tolist()
    assert _plan(ranker, "report", 17, ranker.ids[:512].tolist()) is None
    assert _plan(ranker, "report", 17, [2**63]) is None
    assert _plan(ranker, "report", 17, []) is None
    pos = ranker._exact_positions("report")
    assert pos is not None and len(pos) == len(ranker.ids)
    old = int(pos[-1])
    try:
        # Invalid posting only outside the selected scope must still fall back.
        pos[-1] = pos[-2]
        assert _plan(ranker, "report", 17, ids) is None
    finally:
        pos[-1] = old
    old = float(ranker.doc_len[-1])
    try:
        ranker.doc_len[-1] = np.nan
        assert _plan(ranker, "report", 17, ids) is None
    finally:
        ranker.doc_len[-1] = old
    with patch.object(native, "_load", return_value=None):
        assert _plan(ranker, "report", 17, ids) is None
        assert ranker.search(
            "report", 17, allowed_chunks=ids, allow_native_scope=True
        ) == ranker.search("report", 17, allowed_chunks=ids)


def test_unaligned_current_arrays_and_int32_ids(ranker):
    _available()
    old_ids, old_lengths = ranker.ids, ranker.doc_len
    try:
        values = (old_ids - 2**33).astype(np.int32)
        ranker.ids = np.frombuffer(b"x" + values.tobytes(), dtype=np.int32, offset=1)
        ranker.doc_len = np.frombuffer(b"x" + old_lengths.tobytes(), dtype=np.float32, offset=1)
        assert not ranker.ids.flags.aligned
        ids = ranker.ids[90:136].tolist()
        assert _bits(_plan(ranker, "report invoice shift_carry", 17, ids)) == _bits(
            ranker.search("report invoice shift_carry", 17, allowed_chunks=ids)
        )
    finally:
        ranker.ids, ranker.doc_len = old_ids, old_lengths


def test_adapter_guard_default_sealed_unscoped(monkeypatch, ranker):
    store = Mock()
    store.inram_bm25.return_value = ranker
    store.scoped_chunk_ids.return_value = [1, 2]
    monkeypatch.setenv("AUTOFIND_NATIVE_BM25_SCORE", "1")
    with patch.object(bm25.InRamBM25, "search", autospec=True, return_value=[(1, 2.0)]) as run:
        for enabled, sealed, scope, expected in (
            ("0", False, {1}, {"allowed_chunks": [1, 2], "allow_native": True}),
            ("1", True, {1}, {"allowed_chunks": [1, 2]}),
            ("1", False, None, {"allow_native": True}),
            (
                "1",
                False,
                {1},
                {"allowed_chunks": [1, 2], "allow_native": True, "allow_native_scope": True},
            ),
        ):
            monkeypatch.setenv("AUTOFIND_NATIVE_BM25_SCOPE", enabled)
            store.sealed = sealed
            assert search_candidates.bm25_candidates(
                store, "report", 5, None, lambda _: None, scope_ids=scope
            )
            run.assert_called_with(ranker, "report", 5, **expected)


def test_checksum_mismatch(tmp_path):
    native._load.cache_clear()
    try:
        (tmp_path / "af_bm25_scope.dll").write_bytes(b"not a library")
        (tmp_path / "af_bm25_scope.sha256").write_text("0" * 64, encoding="ascii")
        with patch.object(native, "_DLL_DIR", tmp_path):
            assert native._load() is None
    finally:
        native._load.cache_clear()
