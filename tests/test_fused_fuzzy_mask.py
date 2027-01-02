"""Exact fused mask+literal exclusion and stable native/NumPy threshold."""

from __future__ import annotations

from unittest.mock import patch

import numpy as np
import pytest

from core import native_fuzzy
from core.nameindex import HARD_CAP, NameIndex
from core.store import char_mask


def make_index(names):
    n = len(names)
    # IDs intentionally unrelated to position, same-length rows generate ties.
    ids = np.arange(10000 + n, 10000, -1, dtype=np.int64)
    return NameIndex(
        ids,
        np.array([char_mask(s) for s in names], dtype=np.int64),
        names,
        [s.lower() for s in names],
        [f"C:/synthetic/{s}" for s in names],
        ["text"] * n,
        np.ones(n, dtype=np.int64),
        np.arange(n, dtype=np.float64),
    )


@pytest.fixture
def native(monkeypatch):
    if native_fuzzy._load_mask_rank() is None:
        pytest.skip("optional fused ABI-1 export unavailable")
    monkeypatch.setenv("AUTOFIND_NATIVE_FUZZY", "1")
    monkeypatch.setenv("AUTOFIND_FUSED_FUZZY_MASK", "0")


@pytest.fixture(scope="module")
def mixed():
    return make_index(
        [
            (
                f"report_data_{i:06d}.txt"
                if i % 4 == 0
                else f"r_e_p_o_r_t_{i:06d}.txt"
                if i % 4 == 1
                else f"\u0434\u043e\u043a_r_e_p_o_r_t_{i:06d}.md"
                if i % 4 == 2
                else f"unusual_zebra_qqx_{i:06d}.bin"
            )
            for i in range(4096)
        ]
    )


@pytest.mark.parametrize("needle", ["rpt", "x", "e", "qqx", "r_e", "rtx", "!", "zqzqz", "r t"])
@pytest.mark.parametrize("limit", [1, 28, 100])
def test_fused_matches_native_or_numpy_exactly(mixed, native, monkeypatch, needle, limit):
    skip = set(range(0, 400, 7))
    original = mixed._subsequence(needle, limit, skip)
    monkeypatch.setenv("AUTOFIND_FUSED_FUZZY_MASK", "1")
    with patch.object(
        NameIndex, "_candidates", side_effect=AssertionError("full candidate array built")
    ):
        result = mixed._subsequence(needle, limit, skip)
    assert result == original


@pytest.mark.parametrize("kept", [0, 1, 254, 255, 256, 257])
def test_boundary_threshold_is_preserved(native, monkeypatch, kept):
    idx = make_index([f"needle_{i:04d}" for i in range(400)])
    # Keep exactly the requested count after literal removal.
    skip = set(range(400 - kept))
    native_old = idx._subsequence("ndl", 20, skip)
    ranked, rare = native_fuzzy.rank_masked(idx, "ndl", char_mask("ndl"), skip, 20)
    if kept < 256:
        assert ranked is None and rare.tolist() == list(range(400 - kept, 400))
    else:
        assert rare is None and ranked == native_old
    monkeypatch.setenv("AUTOFIND_FUSED_FUZZY_MASK", "1")
    assert idx._subsequence("ndl", 20, skip) == native_old


def test_ties_keep_same_candidate_order(native, monkeypatch):
    idx = make_index(["abc"] * 500)
    skip = {0, 3, 5, 6, 8}
    expected = idx._subsequence("ac", 12, skip)
    monkeypatch.setenv("AUTOFIND_FUSED_FUZZY_MASK", "1")
    assert idx._subsequence("ac", 12, skip) == expected
    assert [fid for fid, _ in expected] == [int(idx.ids[p]) for p in range(500) if p not in skip][
        :12
    ]


def test_literal_plus_subsequence_and_multi_token_flow(mixed, native, monkeypatch):
    for query in ("report", "rpt", "r_e", "a", "r t", "unusual zebra", "qqx"):
        monkeypatch.setenv("AUTOFIND_FUSED_FUZZY_MASK", "0")
        expected = mixed.search(query, 20)
        monkeypatch.setenv("AUTOFIND_FUSED_FUZZY_MASK", "1")
        assert mixed.search(query, 20) == expected


def test_non_ascii_capped_candidates_never_use_fused(native, monkeypatch):
    idx = make_index(["\u0434\u043e\u043a\u0443\u043c\u0435\u043d\u0442"] * (HARD_CAP + 3))
    expected = idx._subsequence("\u0434", 10, {0})
    assert len(idx._candidates("\u0434")) == HARD_CAP
    monkeypatch.setenv("AUTOFIND_FUSED_FUZZY_MASK", "1")
    with patch.object(native_fuzzy, "rank_masked", side_effect=AssertionError("nonASCII fused")):
        assert idx._subsequence("\u0434", 10, {0}) == expected
        assert idx._subsequence("\t", 10) == []


def test_unsupported_layout_or_older_dll_fallback(mixed, native, monkeypatch):
    expected = mixed._subsequence("rpt", 20, {1, 2})
    monkeypatch.setenv("AUTOFIND_FUSED_FUZZY_MASK", "1")
    with patch.object(native_fuzzy, "_load_mask_rank", return_value=None):
        assert mixed._subsequence("rpt", 20, {1, 2}) == expected
    original = mixed.masks
    mixed.masks = original.astype(np.uint32)
    try:
        assert native_fuzzy.rank_masked(mixed, "rpt", char_mask("rpt"), None, 20) is None
    finally:
        mixed.masks = original


def test_reject_oversized_limits_and_malformed_skip(mixed, native):
    assert native_fuzzy.rank_masked(mixed, "rpt", char_mask("rpt"), {1.5}, 20) is None
    assert native_fuzzy.rank_masked(mixed, "rpt", char_mask("rpt"), {-1}, 20) is None
    assert native_fuzzy.rank_masked(mixed, "rpt", char_mask("rpt"), None, 4097) is None
    assert native_fuzzy.rank_masked(mixed, "\u0434", char_mask("\u0434"), None, 20) is None


def test_flag_requires_existing_native_optin(mixed, monkeypatch):
    monkeypatch.setenv("AUTOFIND_NATIVE_FUZZY", "0")
    monkeypatch.setenv("AUTOFIND_FUSED_FUZZY_MASK", "1")
    with patch.object(
        native_fuzzy, "rank_masked", side_effect=AssertionError("disabled native called")
    ):
        assert mixed._subsequence("rpt", 10)


def make_unaligned(array):
    raw = np.empty(array.nbytes + 1, dtype=np.uint8)
    raw[1:] = array.view(np.uint8)
    result = raw[1:].view(array.dtype)
    assert not result.flags.aligned
    return result


def test_unaligned_real_numeric_views_match_numpy_fallback(mixed, native, monkeypatch):
    labels = ("offsets", "name_chars", "name_len", "masks")
    originals = {label: getattr(mixed, label) for label in labels}
    try:
        for label, array in originals.items():
            setattr(mixed, label, make_unaligned(array))
        assert native_fuzzy.rank_candidates(mixed, "rpt", mixed._candidates("rpt"), 20) is None
        for query in ("rpt", "e", "qqxz", "zzzzzzq", "r_e", "r t"):
            monkeypatch.setenv("AUTOFIND_FUSED_FUZZY_MASK", "0")
            expected = mixed._subsequence(query, 100, {3, 5, 7})
            monkeypatch.setenv("AUTOFIND_FUSED_FUZZY_MASK", "1")
            with patch.object(
                NameIndex, "_candidates", side_effect=AssertionError("unexpected full scan")
            ):
                assert mixed._subsequence(query, 100, {3, 5, 7}) == expected
    finally:
        for label, array in originals.items():
            setattr(mixed, label, array)


def test_persisted_unaligned_mmap_exact(tmp_path, native, monkeypatch):
    from types import SimpleNamespace

    from core import nameindex

    names = [f"report_a{i:05}.txt" for i in range(4097)]
    idx = make_index(names)
    total_bytes = sum(
        len(a)
        for a in (idx.blob_array, idx.name_blob_array, idx.path_blob_array, idx.path_lower_array)
    )
    if total_bytes % 8 == 0:
        names[0] += "x"
        idx = make_index(names)
    store = SimpleNamespace(path=tmp_path / "index.db")
    fingerprint = (4097, 4097, 0.0, 0.0, 0)
    idx.save_sidecar(nameindex.sidecar_path(store), fingerprint)
    mapped = nameindex._load_sidecar(store, fingerprint)
    assert mapped is not None
    assert isinstance(mapped.blob_array, np.memmap)
    assert not mapped.offsets.flags.aligned
    try:
        for q in ("rpt", "e", "qxy"):
            monkeypatch.setenv("AUTOFIND_FUSED_FUZZY_MASK", "0")
            expected = mapped.search(q, 40)
            monkeypatch.setenv("AUTOFIND_FUSED_FUZZY_MASK", "1")
            with patch.object(
                NameIndex, "_candidates", side_effect=AssertionError("unexpected full scan")
            ):
                assert mapped.search(q, 40) == expected
    finally:
        del mapped


def test_bad_length_record_rejects_dense_native(native):
    idx = make_index(["report"] * 400)
    idx.name_len[200] += 1
    assert native_fuzzy.rank_masked(idx, "rpt", char_mask("rpt"), None, 20) is None
