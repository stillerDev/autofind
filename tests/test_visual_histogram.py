"""Integer HSV bin lookup preserves the historical float descriptor exactly."""
from __future__ import annotations

from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image

from core import images


def _legacy(hsv):
    hue = np.histogram(hsv[..., 0], bins=12, range=(0, 255))[0].astype(np.float32)
    sat = np.histogram(hsv[..., 1], bins=4, range=(0, 255))[0].astype(np.float32)
    val = np.histogram(hsv[..., 2], bins=4, range=(0, 255))[0].astype(np.float32)
    return np.concatenate([hue, sat, val])


def test_every_uint8_value_has_the_same_bin():
    for value in range(256):
        hsv = np.full((1, 1, 3), value, dtype=np.uint8)
        assert images._color_histogram(hsv).tobytes() == _legacy(hsv).tobytes()


@pytest.mark.parametrize("mode", ["RGB", "RGBA", "L", "HSV", "P"])
def test_full_feature_vectors_are_bit_exact_for_pillow_modes(mode):
    rng = np.random.default_rng(42)
    for width, height in ((1, 1), (7, 5), (64, 64), (448, 600), (800, 360)):
        data = rng.integers(0, 256, (height, width, 3), dtype=np.uint8)
        image = Image.fromarray(data).convert(mode)
        with patch.object(images, "_color_histogram", _legacy):
            expected = images.visual_features(image)
        actual = images.visual_features(image)
        assert actual.shape == expected.shape
        assert actual.tobytes() == expected.tobytes()


def test_distribution_and_non_contiguous_uint8_arrays_are_exact():
    rng = np.random.default_rng(17)
    for _ in range(100):
        samples = rng.integers(0, 256, (64, 64, 3), dtype=np.uint8)[::2, ::-2]
        assert images._color_histogram(samples).tobytes() == _legacy(samples).tobytes()
