"""Optional HSV tiling preserves the exact separable Pillow descriptor."""
import io

import numpy as np
import pytest
from PIL import Image

from core import images


@pytest.mark.skipif(getattr(Image, "__version__", None) != "12.0.0", reason="verified Pillow version only")
def test_tiled_hsv_pixels_and_visual_vector_exact(monkeypatch):
    monkeypatch.setattr(images, "_HSV_TILE_MIN_PIXELS", 1)
    monkeypatch.setattr(images, "_HSV_TILE_PIXELS", 5000)
    monkeypatch.setenv("AUTOFIND_BORROW_RGB_IMAGES", "0")
    rng = np.random.default_rng(2027)
    shapes = [(256, 200), (257, 513), (513, 257), (1025, 1001), (1001, 1025),
              (2000, 17), (300, 64), (511, 1), (256, 1279)]
    for width, height in shapes:
        random = rng.integers(0, 256, (height, width, 3), dtype=np.uint8)
        checker = np.broadcast_to((np.indices((height, width)).sum(0) % 2 * 255).astype(np.uint8)[..., None],
                                  random.shape).copy()
        for pixels in (random, checker):
            with Image.fromarray(pixels) as im:
                before = im.tobytes()
                monkeypatch.setenv("AUTOFIND_TILED_HSV", "0")
                expected = images._hsv_grid(im)
                reference = images.visual_features(im)
                monkeypatch.setenv("AUTOFIND_TILED_HSV", "1")
                np.testing.assert_array_equal(images._hsv_grid(im), expected)
                assert images.visual_features(im).tobytes() == reference.tobytes()
                assert im.tobytes() == before and im.size == (width, height)


def test_tiled_hsv_default_and_unsupported_source_fallback(monkeypatch):
    monkeypatch.setattr(images, "_HSV_TILE_MIN_PIXELS", 1)
    monkeypatch.setattr(images, "_HSV_TILE_PIXELS", 5000)
    for mode in ("RGB", "RGBA", "L", "P", "CMYK"):
        with Image.new(mode, (300, 301)) as im:
            monkeypatch.setenv("AUTOFIND_TILED_HSV", "0")
            expected = images._hsv_grid(im)
            monkeypatch.delenv("AUTOFIND_TILED_HSV", raising=False)
            np.testing.assert_array_equal(images._hsv_grid(im), expected)
            monkeypatch.setenv("AUTOFIND_TILED_HSV", "1")
            if mode != "RGB":
                np.testing.assert_array_equal(images._hsv_grid(im), expected)
    with Image.new("RGB", (300, 301)) as im:
        im.info["transparency"] = (0, 0, 0)
        monkeypatch.setenv("AUTOFIND_TILED_HSV", "0")
        expected = images._hsv_grid(im)
        monkeypatch.setenv("AUTOFIND_TILED_HSV", "1")
        np.testing.assert_array_equal(images._hsv_grid(im), expected)
        im.info.pop("transparency")
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        buf.seek(0)
        with Image.open(buf) as decoder:
            decoder.load()
            np.testing.assert_array_equal(images._hsv_grid(decoder), images._hsv_grid(im))
        monkeypatch.setattr(Image, "__version__", "12.1.0")
        monkeypatch.setenv("AUTOFIND_TILED_HSV", "0")
        expected = images._hsv_grid(im)
        monkeypatch.setenv("AUTOFIND_TILED_HSV", "1")
        np.testing.assert_array_equal(images._hsv_grid(im), expected)
