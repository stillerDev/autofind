import numpy as np
import pytest
from PIL import Image

from core.ocr import indra


@pytest.mark.parametrize("mode, channels", [("RGB", 3), ("RGBA", 4)])
@pytest.mark.parametrize("shape", [(769, 1401), (1025, 1025), (11, 150001)])
def test_exact_tiled_gray_for_random_pixels_and_partial_tiles(monkeypatch, mode, channels, shape):
    height, width = shape
    rng = np.random.default_rng(42)
    data = rng.integers(0, 256, (height, width, channels), dtype=np.uint8)
    image = Image.fromarray(data, mode)
    monkeypatch.setenv("AUTOFIND_TILED_INDRA_GRAY", "0")
    expected = indra.gray_from_image(image)
    monkeypatch.setenv("AUTOFIND_TILED_INDRA_GRAY", "1")
    actual = indra.gray_from_image(image)
    np.testing.assert_array_equal(actual, expected)
    assert actual.dtype == np.uint8 and actual.flags.c_contiguous
    np.testing.assert_array_equal(np.asarray(image), data)
    image.close()


@pytest.mark.parametrize("mode", ["P", "LA", "CMYK", "RGB", "RGBA"])
def test_modes_with_transparency_or_nonstandard_modes_fall_back(monkeypatch, mode):
    image = Image.new(mode, (1025, 1025))
    if mode in ("RGB", "RGBA"):
        image.info["transparency"] = (0, 0, 0)
    monkeypatch.setenv("AUTOFIND_TILED_INDRA_GRAY", "0")
    expected = indra.gray_from_image(image)
    monkeypatch.setenv("AUTOFIND_TILED_INDRA_GRAY", "1")
    monkeypatch.setattr(image, "crop", lambda *_: pytest.fail("must use legacy conversion"))
    np.testing.assert_array_equal(indra.gray_from_image(image), expected)
    image.close()


def test_small_fallback_and_loaded_png_handle_stays_valid(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTOFIND_TILED_INDRA_GRAY", "1")
    small = Image.new("RGB", (40, 20), (17, 246, 93))
    monkeypatch.setattr(small, "crop", lambda *_: pytest.fail("small image must avoid tiles"))
    assert indra.gray_from_image(small).shape == (20, 40)
    small.close()
    path = tmp_path / "sample.png"
    with Image.new("RGBA", (1401, 769), (123, 32, 201, 111)) as source:
        source.save(path)
    with Image.open(path) as source:
        source.load()
        monkeypatch.setenv("AUTOFIND_TILED_INDRA_GRAY", "0")
        expected = indra.gray_from_image(source)
        monkeypatch.setenv("AUTOFIND_TILED_INDRA_GRAY", "1")
        np.testing.assert_array_equal(indra.gray_from_image(source), expected)
        assert source.getpixel((1400, 768)) == (123, 32, 201, 111)
    path.unlink()
