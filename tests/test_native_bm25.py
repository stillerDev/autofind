"""Bit-exact score and complete ordered-rank comparisons for the optional Rust kernel."""

from unittest.mock import Mock, patch

import numpy as np
import pytest

from core import bm25, search_candidates
from core import native_bm25 as native


def _available():
    if native._load_score() is None:
        pytest.skip("optional checksummed Windows BM25 DLL unavailable")
    if np.__version__.partition(".")[0] != "2":
        pytest.skip("NumPy 2 weak-scalar semantics required")
    assert native._compatible_arithmetic(), "native-calibration mismatch"


def _oracle(positions, tfs, lengths, initial, avg, idf):
    scores = initial.copy()
    # Independent existing NumPy arithmetic, not a reconstruction in Python
    # scalars that could accidentally compare against wrong promotion widths.
    dl = lengths[positions]
    contribution = (
        idf * (tfs * (bm25.K1 + 1.0)) / (tfs + bm25.K1 * (1.0 - bm25.B + bm25.B * dl / avg))
    )
    scores[positions] = np.maximum(scores[positions], contribution.astype(np.float32))
    return scores


@pytest.mark.parametrize("mapped", [False, True])
def test_native_postings_bit_for_bit(mapped):
    _available()
    rng = np.random.default_rng(2027)
    n = 24_819
    positions = np.sort(rng.choice(n, 12_212, replace=False)).astype(np.int32)
    lengths = rng.uniform(0, 16384, n).astype(np.float32)
    lengths[positions[:8]] = [0, -0.0, 0.125, 1.0, 1e-8, 356.0, 65536.0, 16777216.0]
    tfs = rng.integers(0, 65536, len(positions), dtype=np.uint16)
    tfs[:8] = [0, 0, 1, 2, 17, 127, 256, 65535]
    if mapped:
        # Valid unaligned columns can occur in an mmap'd NPZ sidecar.
        positions = np.frombuffer(b"x" + positions.tobytes(), dtype=np.int32, offset=1)
        lengths = np.frombuffer(b"x" + lengths.tobytes(), dtype=np.float32, offset=1)
        tfs = np.frombuffer(b"x" + tfs.tobytes(), dtype=np.uint16, offset=1)
        assert not positions.flags.aligned and not lengths.flags.aligned
    starts = rng.choice(np.array([-0.0, 0.0, 0.03125, 1.0, 6.0, 16.0], dtype=np.float32), n)
    starts[positions[:2]] = -0.0
    cases = [
        (1e-8, 1e-5),
        (1e-4, 1e-7),
        (0.1, 0.01),
        (3.14159265358979, 1.193167),
        (2.1, 0.0),
        (32767.2, 26.1),
        (16777216.0, 128.0),
    ]
    cases += list(zip(rng.uniform(0.25, 2048, 30), rng.uniform(0.001, 100, 30)))
    for avg, idf in cases:
        got = starts.copy()
        expected = _oracle(positions, tfs, lengths, starts, float(avg), float(idf))
        assert native.score_postings(positions, tfs, lengths, got, float(avg), float(idf))
        assert np.array_equal(got.view(np.uint32), expected.view(np.uint32))


def test_invalid_inputs_leave_original_scores_intact():
    _available()
    n = 8300
    pos = np.arange(n, dtype=np.int32)
    tf = np.ones(n, dtype=np.uint16)
    lengths = np.ones(n, dtype=np.float32)
    scores = np.full(n, 0.03125, dtype=np.float32)
    before = scores.tobytes()

    def rejected(p=pos, t=tf, dl=lengths, avg=1.0, idf=1.0):
        assert not native.score_postings(p, t, dl, scores, avg, idf)
        assert scores.tobytes() == before

    for bad in (-1, n, 2**31 - 1, n - 2):
        bad_pos = pos.copy()
        bad_pos[-1] = bad
        rejected(p=bad_pos)
    for bad in (np.nan, np.inf, -np.inf, -1.0, 16777220.0):
        bad_dl = lengths.copy()
        bad_dl[-1] = bad
        rejected(dl=bad_dl)
    for avg in (np.nan, np.inf, -1.0, 0.0, 1e-9, 16777217.0):
        rejected(avg=avg)
    rejected(idf=np.nan)
    rejected(idf=-0.1)
    rejected(p=pos[::2], t=tf[::2])
    rejected(p=pos.astype(np.int64))
    rejected(t=tf.astype(np.int32))
    rejected(t=tf[:-1])
    rejected(dl=scores)
    with patch.object(native, "_compatible_arithmetic", return_value=False):
        rejected()


def _ranker():
    # Broad ordinary terms, CJK via the normal bigram transform, compound
    # identifiers, repeated tokens, several tied lengths and a rare term.
    return bm25.InRamBM25.build(
        [
            (
                90000 - i * 3,
                "report отчёт 中文报告 shift_carry "
                + "report " * (i % 3)
                + ("prefix " if i % 4 else "prefixed ")
                + ("raretext " if i % 59 == 0 else "")
                + ("化学 " if i % 2 == 0 else ""),
            )
            for i in range(9000)
        ]
    )


def test_native_rank_keeps_ties_unicode_tokens_scope_and_fallback():
    _available()
    index = _ranker()
    queries = (
        "report",
        "report shift",
        "OTЧЁТ",
        "отчёт report отчёт",
        "中文报告",
        "shift_carry report",
        "prefix report",
        "raretext",
        "absent",
    )
    calls = []
    original = native.score_postings

    def counted(*args, **kwargs):
        result = original(*args, **kwargs)
        calls.append(result)
        return result

    with patch.object(native, "score_postings", side_effect=counted):
        for query in queries:
            for limit in (1, 17, 93):
                for allowed in (None, [], index.ids[::97].tolist()):
                    want = index.search(query, limit, allowed_chunks=allowed)
                    got = index.search(query, limit, allowed_chunks=allowed, allow_native=True)
                    assert got == want
    assert sum(calls) > 40


def test_candidate_adapter_never_gates_sealed_or_default(monkeypatch):
    index = _ranker()
    store = Mock()
    store.inram_bm25.return_value = index
    with patch.object(bm25.InRamBM25, "search", autospec=True, return_value=[(1, 2.0)]) as run:
        for enabled, sealed, expected in (
            ("0", False, {}),
            ("1", True, {}),
            ("1", False, {"allow_native": True}),
        ):
            monkeypatch.setenv("AUTOFIND_NATIVE_BM25_SCORE", enabled)
            store.sealed = sealed
            assert search_candidates.bm25_candidates(store, "report", 5, None, lambda _: None)
            run.assert_called_with(index, "report", 5, **expected)


def test_checksum_mismatch_or_missing_dll(tmp_path):
    native._load_score.cache_clear()
    native._compatible_arithmetic.cache_clear()
    try:
        (tmp_path / "af_bm25.dll").write_bytes(b"not a library")
        (tmp_path / "af_bm25.sha256").write_text("0" * 64, encoding="ascii")
        with patch.object(native, "_DLL_DIR", tmp_path):
            assert not native._compatible_arithmetic()
            assert native._load_score() is None
    finally:
        native._load_score.cache_clear()
        native._compatible_arithmetic.cache_clear()
