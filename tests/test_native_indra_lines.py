"""Check exact detector line aggregates, geometry and fallback policy."""

import struct
from unittest.mock import patch

import numpy as np
import pytest

from core.ocr import indra
from core.ocr import native_indra as native


def _available():
    if native._load_reduce() is None:
        pytest.skip("optional checksummed Windows Rust Indra library unavailable")


def _oracle(out, labels, count):
    h, w = labels.shape
    owned = labels.ravel() > 0
    lab = labels.ravel()[owned] - 1
    counts = np.bincount(lab, minlength=count)
    rows = np.repeat(np.arange(h, dtype=np.float32), w)[owned]
    cols = np.tile(np.arange(w, dtype=np.float32), h)[owned]
    cy = (rows + 0.5) * indra.OUT_STRIDE
    top = np.bincount(lab, weights=cy - out[1].ravel()[owned], minlength=count)
    bot = np.bincount(lab, weights=cy + out[2].ravel()[owned], minlength=count)
    left = np.full(count, w, dtype=np.int64)
    right = np.full(count, -1, dtype=np.int64)
    np.minimum.at(left, lab, cols.astype(np.int64))
    np.maximum.at(right, lab, cols.astype(np.int64))
    return counts, top, bot, left, right


def _boxes(out, h, w):
    return b"".join(
        struct.pack("<dddd", b.x0, b.y0, b.x1, b.y1) for b in indra.decode_lines(out, h, w)
    )


@pytest.mark.parametrize("h,w,count", [(65, 67, 1), (129, 72, 37), (127, 117, 131), (128, 256, 2)])
def test_exact_ordered_f32_weights_f64_reduction(h, w, count):
    _available()
    rng = np.random.default_rng(h * w)
    labels = rng.integers(0, count + 1, (h, w), dtype=np.int32)
    labels[0, :] = 0
    # Uneven magnitudes and mixed signs reveal f64 accumulation order.
    arr = rng.uniform(-1e8, 1e8, (3, h, w)).astype(np.float32)
    arr[:, ::3, :] *= np.float32(0.00001)
    arr[:, ::7, :] *= np.float32(0.0000003)
    arr[:, ::11, :] = np.float32(-0.0)
    arr[:, 0, :] = np.nan  # unowned pixels do not contribute
    expected = _oracle(arr, labels, count)
    got = native.reduce_lines(arr, labels, count, h, w)
    assert got is not None
    for a, b in zip(expected, got):
        assert a.dtype == b.dtype and np.array_equal(a.view(np.uint64), b.view(np.uint64))


def test_box_order_lone_pixels_and_batch_shape_exact(monkeypatch):
    _available()
    rng = np.random.default_rng(42)
    arr = rng.normal(0, 40, (3, 132, 195)).astype(np.float32)
    arr[0] = 0
    arr[0, 13:17, 14:114] = 0.51
    arr[0, 36:39, 25:160] = 1
    arr[0, 55:64, 7:51] = 0.75
    arr[0, 55:64, 66:88] = 0.99
    arr[0, 11, 190] = 0.51
    arr[0, 131, 0] = 1  # singleton noise
    for image in (arr, arr[None, ...], arr.copy()):
        monkeypatch.setenv("AUTOFIND_NATIVE_INDRA_LINES", "0")
        expected = _boxes(image, 132, 195)
        monkeypatch.setenv("AUTOFIND_NATIVE_INDRA_LINES", "1")
        with patch.object(native, "reduce_lines", wraps=native.reduce_lines) as reducer:
            assert _boxes(image, 132, 195) == expected
            reducer.assert_called_once()
        assert len(expected) // 32 == 4


def test_native_invalid_input_and_policy(monkeypatch):
    arr = np.zeros((3, 64, 64), dtype=np.float32)
    arr[0, 2:4, :] = 1
    labels, count = indra._label_components(arr[0] > 0.5)
    assert native.reduce_lines(arr.astype(np.float64), labels, count, 64, 64) is None
    assert native.reduce_lines(arr[:, :, ::-1], labels, count, 64, 64) is None
    assert native.reduce_lines(arr, labels.astype(np.int64), count, 64, 64) is None
    assert native.reduce_lines(arr, labels, count, 62, 64) is None
    assert native.reduce_lines(arr, labels, count, 64, 63) is None
    with patch.object(native, "_load_reduce", return_value=None):
        assert native.reduce_lines(arr, labels, count, 64, 64) is None
    monkeypatch.setenv("AUTOFIND_NATIVE_INDRA_LINES", "0")
    with patch.object(native, "reduce_lines", side_effect=AssertionError("not opted in")):
        expected = _boxes(arr, 64, 64)
    monkeypatch.setenv("AUTOFIND_NATIVE_INDRA_LINES", "1")
    with patch.object(native, "reduce_lines", return_value=None):
        assert _boxes(arr, 64, 64) == expected
    _available()
    for bad in (-1, count + 1, 2**31 - 1):
        broken = labels.copy()
        broken[-1, -1] = bad
        assert native.reduce_lines(arr, broken, count, 64, 64) is None
    for bad in (np.nan, np.inf, -np.inf):
        nonfinite = arr.copy()
        nonfinite[1, 2, 2] = bad
        assert native.reduce_lines(nonfinite, labels, count, 64, 64) is None


def test_mismatched_library_checksum(tmp_path):
    native._load_reduce.cache_clear()
    try:
        (tmp_path / "af_indra.dll").write_bytes(b"not a library")
        (tmp_path / "af_indra.sha256").write_text("0" * 64, encoding="ascii")
        with patch.object(native, "_DLL_DIR", tmp_path):
            assert native._load_reduce() is None
    finally:
        native._load_reduce.cache_clear()
