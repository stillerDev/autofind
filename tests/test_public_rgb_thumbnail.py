"""Non-mutating public RGB thumbnails preserve exact Pillow 12.0.0 output."""
import io

import numpy as np
import pytest
from PIL import Image

from core import images


@pytest.mark.skipif(getattr(Image, "__version__", None) != "12.0.0", reason="verified Pillow version only")
def test_public_thumbnail_geometry_pixels_and_jpeg_bytes(monkeypatch):
    monkeypatch.setenv("AUTOFIND_BORROW_RGB_IMAGES", "0")
    monkeypatch.setattr(images, "_PUBLIC_THUMBNAIL_MIN_PIXELS", 1)
    rng = np.random.default_rng(2027)
    shapes = [(1, 21), (21, 1), (2, 19), (19, 2), (17, 17), (33, 17), (17, 33),
              (999, 333), (333, 999), (800, 801), (1025, 1001), (1001, 1025)]
    shapes += [(int(rng.integers(1, 128)), int(rng.integers(1, 128))) for _ in range(35)]
    for width, height in shapes:
        image = Image.fromarray(rng.integers(0, 256, (height, width, 3), dtype=np.uint8))
        image.info["fixture"] = "preserve"
        source = image.tobytes()
        for size in (1, 2, 7, 32, 127, 320, max(image.size)+1):
            with image.copy() as expected:
                expected.thumbnail((size, size), images.RESAMPLE)
                monkeypatch.setenv("AUTOFIND_PUBLIC_RGB_THUMBNAIL", "1")
                actual = images._public_rgb_thumbnail(image, size)
                if max(image.size) > size:
                    assert actual is not None
                    assert actual.size == expected.size
                    assert actual.tobytes() == expected.tobytes()
                    actual.close()
                else:
                    assert actual is None
                monkeypatch.setenv("AUTOFIND_PUBLIC_RGB_THUMBNAIL", "0")
                legacy = images.thumbnail_bytes(image, size=size)
                monkeypatch.setenv("AUTOFIND_PUBLIC_RGB_THUMBNAIL", "1")
                assert images.thumbnail_bytes(image, size=size) == legacy
        assert image.size == (width, height)
        assert image.mode == "RGB" and image.tobytes() == source
        assert image.info["fixture"] == "preserve"
        image.close()


def test_unverified_modes_versions_and_decoder_subclasses_keep_legacy(monkeypatch):
    monkeypatch.setenv("AUTOFIND_BORROW_RGB_IMAGES", "0")
    monkeypatch.setenv("AUTOFIND_PUBLIC_RGB_THUMBNAIL", "1")
    monkeypatch.setattr(images, "_PUBLIC_THUMBNAIL_MIN_PIXELS", 1)
    for mode in ("RGBA", "L", "P", "CMYK"):
        with Image.new(mode, (50, 40)) as im:
            assert images._public_rgb_thumbnail(im, 10) is None
    with Image.new("RGB", (50, 40)) as original:
        encoded = io.BytesIO()
        original.save(encoded, format="PNG")
        encoded.seek(0)
        with Image.open(encoded) as decoder:
            decoder.load()
            assert images._public_rgb_thumbnail(decoder, 10) is None
        monkeypatch.setattr(Image, "__version__", "12.1.0")
        assert images._public_rgb_thumbnail(original, 10) is None
    monkeypatch.setattr(Image, "__version__", "12.0.0")
    with Image.new("RGB", (50, 40)) as original:
        assert images._public_rgb_thumbnail(original, 0) is None
        monkeypatch.setenv("AUTOFIND_BORROW_RGB_IMAGES", "1")
        assert images._public_rgb_thumbnail(original, 10) is None
