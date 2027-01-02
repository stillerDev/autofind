"""Exact Indra deskew score parity and conservative native fallback."""
from __future__ import annotations

import math

import numpy as np
import pytest

from core.ocr import indra, native_deskew


@pytest.fixture
def native(monkeypatch):
    if native_deskew._load() is None:
        pytest.skip("optional checksummed Windows x64 DLL unavailable")
    monkeypatch.delenv("AUTOFIND_NATIVE_INDRA_DESKEW", raising=False)
    return native_deskew.row_sharpness


@pytest.mark.parametrize("shape", [(1, 1), (1, 17), (17, 1), (9, 14), (25, 33), (73, 86), (400, 201), (349, 800)])
def test_exact_score_on_random_odd_and_skinny_images(native, shape):
    rng = np.random.default_rng(42)
    ink = rng.integers(0, 256, shape, dtype=np.uint8)
    angles = [-45., -11.7, -0.005, 0., 0.1, 13., 17.1, 45., 90., 180.]
    for angle in angles:
        assert native(ink, angle) == indra._row_sharpness(ink, angle), (shape, angle)


@pytest.mark.parametrize("fill", [0, 1, 128, 255])
def test_constant_fields_and_exact_angular_ties(native, monkeypatch, fill):
    ink = np.full((31, 33), fill, dtype=np.uint8)
    angles = indra._steps(-45, 45, 2)
    scores = [indra._row_sharpness(ink, a) for a in angles]
    assert [native(ink, a) for a in angles] == scores
    expected = indra._best(ink, angles)
    monkeypatch.setenv("AUTOFIND_NATIVE_INDRA_DESKEW", "1")
    assert indra._best(ink, angles) == expected
    if not fill:
        assert expected == angles[0]  # exact ties keep existing first angle


def test_largest_integer_bound_and_half_pixel_rounding(native):
    ink = np.full((800, 800), 255, dtype=np.uint8)
    ink[::2] = 0
    assert native(ink, 0.) == 799 * (800 * 255) ** 2 == indra._row_sharpness(ink, 0.)
    # Half-integer sampling at a 90 degree turn with odd/even shape.
    checker = (np.indices((12, 15)).sum(axis=0) % 4).astype(np.uint8)
    for angle in (-90., 90., 270.):
        assert native(checker, angle) == indra._row_sharpness(checker, angle)


def test_native_estimated_angle_matches_full_original_grid(native, monkeypatch):
    gray = np.full((350, 575), 255, dtype=np.uint8)
    for y in range(50, 280, 23):
        gray[y:y + 10, 40:500:2] = 0
    tilted = indra.rotate(gray, 9.2, True)
    expected = indra.estimate_skew(tilted)
    monkeypatch.setenv("AUTOFIND_NATIVE_INDRA_DESKEW", "1")
    assert indra.estimate_skew(tilted) == expected
    assert abs(expected + 9.2) <= 0.3
    assert indra.estimate_skew(np.full((110, 125), 255, dtype=np.uint8)) == 0.0


def test_unsupported_layout_dtype_shape_and_angles_fall_back():
    ink = np.zeros((15, 17), dtype=np.uint8)
    for invalid in (ink.T, ink[:, ::-1], ink.astype(np.int16), ink[:0], np.zeros((801, 1), np.uint8)):
        assert native_deskew.row_sharpness(invalid, 7.) is None
    assert native_deskew.row_sharpness(ink, math.inf) is None
    assert native_deskew.row_sharpness(ink, math.nan) is None


def test_missing_dll_or_wrong_hash_does_not_load(monkeypatch, tmp_path):
    ink = np.arange(60, dtype=np.uint8).reshape((6, 10))
    monkeypatch.delenv("AUTOFIND_NATIVE_INDRA_DESKEW", raising=False)
    expected = indra._row_sharpness(ink, 7.)
    monkeypatch.setattr(native_deskew, "_DLL_DIR", tmp_path)
    monkeypatch.setenv("AUTOFIND_NATIVE_INDRA_DESKEW", "1")
    native_deskew._load.cache_clear()
    try:
        assert indra._row_sharpness(ink, 7.) == expected
        (tmp_path / "af_indra_deskew.dll").write_bytes(b"not a library")
        (tmp_path / "af_indra_deskew.sha256").write_text("0" * 64, encoding="ascii")
        native_deskew._load.cache_clear()
        assert indra._row_sharpness(ink, 7.) == expected
    finally:
        native_deskew._load.cache_clear()


def test_not_enabled_without_flag(monkeypatch):
    ink = np.arange(30, dtype=np.uint8).reshape(5, 6)
    monkeypatch.delenv("AUTOFIND_NATIVE_INDRA_DESKEW", raising=False)

    def unexpected(*_):
        raise AssertionError("disabled kernel called")

    monkeypatch.setattr(native_deskew, "row_sharpness", unexpected)
    assert indra._row_sharpness(ink, 0.) == 4 * (6 * 6) ** 2


def test_wrong_abi_is_rejected(native, monkeypatch):
    native_deskew._load.cache_clear()
    monkeypatch.setattr(native_deskew, "_ABI", 999)
    try:
        assert native_deskew._load() is None
        ink = np.zeros((17, 15), dtype=np.uint8)
        assert native(ink, 7.0) is None
    finally:
        native_deskew._load.cache_clear()

def test_runtime_promotion_guard(monkeypatch):
    native_deskew._load.cache_clear()
    monkeypatch.setattr(native_deskew.np, "__version__", "1.26.4")
    try:
        assert native_deskew._load() is None
    finally:
        native_deskew._load.cache_clear()


def test_runtime_calibration_mismatch_is_rejected(native, monkeypatch):
    native_deskew._load.cache_clear()
    monkeypatch.setattr(native_deskew, "_matches_runtime", lambda _: False)
    try:
        assert native_deskew._load() is None
        ink = np.zeros((15, 17), dtype=np.uint8)
        assert native(ink, 17.1) is None
    finally:
        native_deskew._load.cache_clear()
