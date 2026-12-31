import hashlib

import pytest
from PIL import Image, ImageDraw, ImageOps

from core import image_service
from core.config import IndexConfig
from core.store import Store

CASES = [("PNG", "RGBA", 1), ("PNG", "P", 1), ("PNG", "L", 6),
         *(("JPEG", "RGB", i) for i in range(1, 9)), ("JPEG", "CMYK", 6),
         ("WEBP", "RGBA", 1), ("WEBP", "RGB", 6), ("BMP", "RGB", 1),
         ("GIF", "P", 1), ("TIFF", "RGB", 6), ("TIFF", "RGBA", 1), ("TIFF", "I;16", 1)]


def _index_image(path, config):
    stamp = path.stat()
    with Store(config.db_path, ram_bm25=False) as store:
        return store.upsert_file(str(path), stamp.st_size, stamp.st_mtime, hashlib.sha256(path.read_bytes()).digest(), "image")


@pytest.mark.parametrize("fmt, mode, orientation", CASES)
def test_private_decoded_preview_matches_png_bytes_for_all_formats(tmp_path, monkeypatch, fmt, mode, orientation):
    if fmt == "WEBP" and not Image.registered_extensions().get(".webp"):
        pytest.skip("optional WebP decoder not installed")
    config = IndexConfig(home=tmp_path / "home", privacy=False)
    config.home.mkdir()
    path = tmp_path / f"preview.{fmt.lower()}"
    with Image.new("RGBA", (121, 97), (23, 70, 200, 65)) as source:
        draw = ImageDraw.Draw(source)
        draw.rectangle((12, 17, 51, 83), fill=(234, 65, 123, 231))
        draw.ellipse((63, 12, 120, 54), fill=(30, 235, 120, 170))
        image = source.convert("L").convert("I;16") if mode == "I;16" else source.convert(mode)
        exif = Image.Exif()
        exif[274] = orientation
        kwargs = {"exif": exif} if fmt in ("PNG", "JPEG", "WEBP", "TIFF") else {}
        if fmt == "GIF":
            kwargs.update(save_all=True, append_images=[image.transpose(Image.Transpose.FLIP_LEFT_RIGHT)], duration=10, loop=0, transparency=0)
        image.save(path, format=fmt, **kwargs)
        image.close()
    file_id = _index_image(path, config)
    def reader():
        return Store(config.db_path, readonly=True, ram_bm25=False)
    original = path.read_bytes()
    monkeypatch.setattr(image_service, "_PREVIEW_BORROW_MIN_PIXELS", 1)
    monkeypatch.setenv("AUTOFIND_BORROW_PREVIEW_PIXELS", "0")
    expected = image_service.thumbnail(reader, file_id, config, preview=True)
    assert expected
    monkeypatch.setenv("AUTOFIND_BORROW_PREVIEW_PIXELS", "1")
    assert image_service.thumbnail(reader, file_id, config, preview=True) == expected
    assert path.read_bytes() == original
    path.unlink()


def test_old_pillow_function_falls_back_to_copy(tmp_path, monkeypatch):
    config = IndexConfig(home=tmp_path / "home", privacy=False)
    config.home.mkdir()
    path = tmp_path / "image.png"
    Image.new("RGBA", (40, 30), (10, 20, 30, 80)).save(path)
    file_id = _index_image(path, config)
    def reader():
        return Store(config.db_path, readonly=True, ram_bm25=False)
    monkeypatch.setenv("AUTOFIND_BORROW_PREVIEW_PIXELS", "0")
    expected = image_service.thumbnail(reader, file_id, config, preview=True)
    original = ImageOps.exif_transpose
    def legacy(image):
        return original(image)
    monkeypatch.setattr(ImageOps, "exif_transpose", legacy)
    monkeypatch.setattr(image_service, "_PREVIEW_BORROW_MIN_PIXELS", 1)
    monkeypatch.setenv("AUTOFIND_BORROW_PREVIEW_PIXELS", "1")
    assert image_service.thumbnail(reader, file_id, config, preview=True) == expected
