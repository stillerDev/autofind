"""Optional native file-vector scoring keeps exact NumPy float32 order and ties."""
from unittest.mock import patch

import numpy as np
import pytest

from core import filevec, native_filevec


@pytest.mark.parametrize("dim", [8, 17, 383, 384, 512])
def test_native_filevec_bit_exact_and_default_fallback(monkeypatch, dim):
    rng = np.random.default_rng(dim)
    bits = rng.integers(0, 256, size=(5001, (dim + 7) // 8), dtype=np.uint8)
    bits[-5:] = bits[0]
    queries = [rng.standard_normal(dim, dtype=np.float32), np.zeros(dim, np.float32),
               rng.integers(-1, 2, size=dim).astype(np.float32),
               np.full(dim, np.nextafter(np.float32(0), np.float32(1)), dtype=np.float32)]
    queries.append(queries[0].copy())
    queries[-1][::3] = 0
    monkeypatch.setenv("AUTOFIND_NATIVE_FILEVEC", "0")
    with patch.object(native_filevec, "lut_scores_native", side_effect=AssertionError("disabled native called")):
        expected = [filevec.lut_scores(bits, q) for q in queries]
    monkeypatch.setenv("AUTOFIND_NATIVE_FILEVEC", "1")
    with patch.object(native_filevec, "_load_scores", return_value=None):
        assert all(filevec.lut_scores(bits, q).tobytes() == ref.tobytes() for q, ref in zip(queries, expected))
    if native_filevec._load_scores() is None:
        pytest.skip("optional checked Windows x64 DLL unavailable")
    with patch.object(native_filevec, "lut_scores_native", wraps=native_filevec.lut_scores_native) as native:
        for query, ref in zip(queries, expected):
            actual = filevec.lut_scores(bits, query)
            assert actual.tobytes() == ref.tobytes()
            assert np.argpartition(-actual, 49)[:50].tolist() == np.argpartition(-ref, 49)[:50].tolist()
        assert native.call_count == len(queries)


def test_native_filevec_rejects_unsupported_layout_indices_and_nonfinite(monkeypatch, tmp_path):
    bits = np.zeros((5000, 4), dtype=np.uint8)
    tables = np.zeros((4, 256), dtype=np.float32)
    active = np.array([0, 1, 2, 3], dtype=np.int64)
    for candidate, lut, columns in (
        (bits[::2], tables, active), (bits[:, ::-1], tables, active),
        (bits.astype(np.int8), tables, active), (bits, tables[:, :255], active),
        (bits, tables, np.array([0, 0])), (bits, tables, np.array([1, 0])),
        (bits, tables, np.array([-1, 2])), (bits, tables, np.array([0, 4])),
        (bits, tables, np.array([], dtype=np.int64)),
    ):
        assert native_filevec.lut_scores_native(candidate, lut, columns) is None
    bad = tables.copy()
    bad[0, 0] = np.nan
    assert native_filevec.lut_scores_native(bits, bad, active) is None
    # A mismatched checksum, even for an existing file, is never executed.
    (tmp_path / "af_filevec.dll").write_bytes(b"not a library")
    (tmp_path / "af_filevec.sha256").write_text("0" * 64, encoding="ascii")
    loader = native_filevec._load_scores
    loader.cache_clear()
    try:
        with patch.object(native_filevec, "_DLL_DIR", tmp_path), patch.object(native_filevec.C, "CDLL") as load:
            assert loader() is None
            load.assert_not_called()
    finally:
        loader.cache_clear()
    monkeypatch.setenv("AUTOFIND_NATIVE_FILEVEC", "0")
    q = np.arange(32, dtype=np.float32)
    q[0] = np.nan
    expected = filevec.lut_scores(bits, q)
    monkeypatch.setenv("AUTOFIND_NATIVE_FILEVEC", "1")
    assert filevec.lut_scores(bits, q).tobytes() == expected.tobytes()


def test_native_filevec_matches_integrated_tiled_default(monkeypatch):
    rng = np.random.default_rng(2027)
    bits = rng.integers(0, 256, size=(131_073, 48), dtype=np.uint8)
    bits[-8:] = bits[0]
    query = rng.standard_normal(384, dtype=np.float32)
    query[::7] = 0
    monkeypatch.setenv("AUTOFIND_NATIVE_FILEVEC", "0")
    expected = filevec.lut_scores(bits, query)
    if native_filevec._load_scores() is None:
        pytest.skip("optional checked Windows x64 DLL unavailable")
    monkeypatch.setenv("AUTOFIND_NATIVE_FILEVEC", "1")
    actual = filevec.lut_scores(bits, query)
    assert actual.tobytes() == expected.tobytes()
    assert np.argpartition(-actual, 49)[:50].tolist() == np.argpartition(-expected, 49)[:50].tolist()
