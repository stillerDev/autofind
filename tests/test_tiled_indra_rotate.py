"""Large page deskew keeps exact global coordinates and bounded scratch."""
from __future__ import annotations

from unittest.mock import patch

import numpy as np
import pytest

from core.ocr import indra


@pytest.mark.parametrize("replicate", [False, True])
@pytest.mark.parametrize("degrees", [0.0, 0.1, -3.2, 45.0, 90.0, -89.9, 179.0])
def test_tiled_rotate_exact_on_odd_strided_pages(monkeypatch, replicate, degrees):
    rng = np.random.default_rng(2027)
    pages = [rng.integers(0, 256, (37, 53), dtype=np.uint8),
             rng.integers(0, 256, (37, 53), dtype=np.uint8)[::-1, ::-2],
             rng.integers(0, 256, (1, 29), dtype=np.uint8),
             rng.integers(0, 256, (29, 1), dtype=np.uint8)]
    monkeypatch.setattr(indra, "_ROTATE_TILE_SIDE", 11)
    for page in pages:
        monkeypatch.setattr(indra, "_ROTATE_TILE_MIN_PIXELS", 10**9)
        expected = indra.rotate(page, degrees, replicate)
        before = page.tobytes()
        monkeypatch.setattr(indra, "_ROTATE_TILE_MIN_PIXELS", 1)
        with patch.object(indra, "_rotate_region", wraps=indra._rotate_region) as tile:
            actual = indra.rotate(page, degrees, replicate)
            assert all(args.args[7] - args.args[6] <= 11 and args.args[9] - args.args[8] <= 11
                       for args in tile.call_args_list)
        assert actual.dtype == expected.dtype == np.uint8
        assert actual.tobytes() == expected.tobytes()
        assert page.tobytes() == before


def test_default_large_rotation_matches_full_page(monkeypatch):
    page = np.random.default_rng(42).integers(0, 256, (1025, 1031), dtype=np.uint8)
    with monkeypatch.context() as legacy:
        legacy.setattr(indra, "_ROTATE_TILE_MIN_PIXELS", 10**12)
        expected = indra.rotate(page, -2.35, True)
    assert indra.rotate(page, -2.35, True).tobytes() == expected.tobytes()
