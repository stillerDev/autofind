"""Large screenshot dedupe compares exact decoded RGBA pixels in bounded stripes."""
from __future__ import annotations

import pytest
from PIL import Image, ImageDraw

from core.index_image_dedupe import same_pixels


@pytest.mark.parametrize("mode,fill,changed,extension", [
    ("RGB", (22, 72, 131), (23, 72, 131), "png"),
    ("RGBA", (22, 72, 131, 0), (23, 72, 131, 0), "png"),
    ("LA", (22, 0), (22, 1), "png"),
    ("L", 22, 23, "png"),
    ("1", 0, 1, "png"),
    ("CMYK", (22, 72, 131, 4), (23, 72, 131, 4), "tiff"),
    ("P", 1, 2, "png"),
    ("I;16", 22, 64000, "png"),
])
def test_large_mode_exact_equivalence(tmp_path, monkeypatch, mode, fill, changed, extension):
    a = tmp_path / f"a.{extension}"
    b = tmp_path / f"b.{extension}"
    c = tmp_path / f"c.{extension}"
    image = Image.new(mode, (1031, 1000), fill)
    if mode == "P":
        # Distinct palette entries, including alpha from PNG transparency.
        image.putpalette([0, 0, 0, 23, 71, 133, 24, 71, 133] + [0] * (768-9))
        image.info["transparency"] = bytes([255, 0, 0])
    image.save(a)
    image.save(b)
    # First pixel in second stripe, and last row (tail shorter than a stripe).
    image.putpixel((0, 262144 // image.width), changed)
    image.putpixel((1030, 999), changed)
    image.save(c)
    image.close()
    with Image.open(a) as decoded:
        assert decoded.width * decoded.height > 1_000_000
    monkeypatch.setenv("AUTOFIND_TILED_IMAGE_DEDUPE", "0")
    expected = [same_pixels(str(a), str(p)) for p in (b, c)]
    assert expected == [True, False]
    monkeypatch.setenv("AUTOFIND_TILED_IMAGE_DEDUPE", "1")
    assert [same_pixels(str(a), str(p)) for p in (b, c)] == expected
    # No lingering Pillow file mappings on Windows.
    a.unlink()
    b.unlink()
    c.unlink()


def test_large_palette_equivalent_colors_and_first_frame(tmp_path, monkeypatch):
    a, b = tmp_path / "a.gif", tmp_path / "b.gif"
    # Same visible RGBA color even when indices and other animation
    # frames differ, matching the original first-frame policy.
    palette = [0, 0, 0, 20, 40, 60, 20, 40, 60, 255, 255, 0] + [0] * (768-12)
    p = Image.new("P", (1031, 1000), 1)
    p.putpalette(palette)
    q = Image.new("P", p.size, 2)
    q.putpalette(palette)
    tail = Image.new("P", p.size, 3)
    tail.putpalette(palette)
    p.save(a, save_all=True, append_images=[tail], optimize=False)
    q.save(b, save_all=True, append_images=[p], optimize=False)
    for mode in ("0", "1"):
        monkeypatch.setenv("AUTOFIND_TILED_IMAGE_DEDUPE", mode)
        assert same_pixels(str(a), str(b))


def test_large_jpeg_and_mismatched_mode(tmp_path, monkeypatch):
    a, b, c = tmp_path / "a.jpg", tmp_path / "b.jpg", tmp_path / "c.png"
    img = Image.new("RGB", (1200, 900), "navy")
    ImageDraw.Draw(img).rectangle((130, 230, 930, 760), fill="red")
    img.save(a, quality=91)
    img.save(b, quality=91)
    img.convert("RGBA").save(c)
    for mode in ("0", "1"):
        monkeypatch.setenv("AUTOFIND_TILED_IMAGE_DEDUPE", mode)
        assert same_pixels(str(a), str(b))
        assert not same_pixels(str(a), str(c))
        assert not same_pixels(str(a), str(tmp_path / "missing.png"))

