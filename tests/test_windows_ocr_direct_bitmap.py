"""Direct Windows OCR input is byte-identical to decoding the old lossless PNG."""
from __future__ import annotations

import asyncio
import io
import sys
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw, ImageFont

from core.ocr import ocr_page, result_dict
from core.ocr.engine import WindowsOcr, _direct_ocr_bitmap


def test_direct_input_is_explicit_and_never_ignores_metadata(monkeypatch):
    im = Image.new("RGB", (37, 17), "red")
    monkeypatch.delenv("AUTOFIND_DIRECT_WINDOWS_OCR", raising=False)
    assert _direct_ocr_bitmap(im) is None
    monkeypatch.setenv("AUTOFIND_DIRECT_WINDOWS_OCR", "1")
    for mode in ("RGBA", "L", "P", "CMYK"):
        assert _direct_ocr_bitmap(im.convert(mode)) is None
    for key in ("transparency", "exif", "icc_profile", "unknown-future-key"):
        im.info[key] = "metadata"
        assert _direct_ocr_bitmap(im) is None
        im.info.clear()


async def _decode_png(im):
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    payload = io.BytesIO()
    im.convert("RGB").save(payload, "PNG")
    with InMemoryRandomAccessStream() as stream, DataWriter(stream) as writer:
        writer.write_bytes(payload.getvalue())
        await writer.store_async()
        await writer.flush_async()
        stream.seek(0)
        decoder = await BitmapDecoder.create_async(stream)
        return await decoder.get_software_bitmap_async()


def _bitmap_facts(bitmap):
    from winrt.windows.storage.streams import Buffer

    buf = Buffer(4 * bitmap.pixel_width * bitmap.pixel_height)
    bitmap.copy_to_buffer(buf)
    return (bitmap.pixel_width, bitmap.pixel_height, bitmap.dpi_x, bitmap.dpi_y,
            bitmap.bitmap_pixel_format, bitmap.bitmap_alpha_mode, bytes(memoryview(buf)))


@pytest.mark.parametrize("size", [(1, 1), (347, 201), (1133, 715)])
def test_exact_winrt_bitmap_including_alpha_channels_and_strip_seams(monkeypatch, size):
    pytest.importorskip("winrt.windows.graphics.imaging")
    import numpy as np

    pixels = np.random.default_rng(42).integers(0, 256, (size[1], size[0], 3), dtype=np.uint8)
    im = Image.fromarray(pixels)
    monkeypatch.setenv("AUTOFIND_DIRECT_WINDOWS_OCR", "1")
    bitmap = _direct_ocr_bitmap(im)
    assert bitmap is not None
    with bitmap, asyncio.run(_decode_png(im)) as baseline:
        assert _bitmap_facts(bitmap) == _bitmap_facts(baseline)
    assert im.tobytes() == pixels.tobytes()


@pytest.mark.skipif(sys.platform != "win32", reason="requires WinRT")
def test_unsupported_bitmap_projection_keeps_legacy_png(monkeypatch):
    import winrt.windows.graphics.imaging as imaging

    class Unavailable:
        def __init__(self, *args):
            raise OSError("old projection")

    im = Image.new("RGB", (70, 27), (11, 92, 48))
    monkeypatch.setenv("AUTOFIND_DIRECT_WINDOWS_OCR", "1")
    monkeypatch.setattr(imaging, "SoftwareBitmap", Unavailable)
    calls = []

    async def consume(_engine, data):
        with Image.open(io.BytesIO(data)) as decoded:
            assert decoded.tobytes() == im.tobytes()
        calls.append(True)
        return "example text", []

    with (patch.object(WindowsOcr, "_get_engine", return_value=object()),
          patch("core.ocr.engine._recognize_bytes", consume)):
        assert WindowsOcr().recognize(im).text == "example text"
    assert calls == [True]


@pytest.mark.skipif(not WindowsOcr().available(), reason="requires real Windows OCR")
@pytest.mark.parametrize("borrow", ["0", "1"])
def test_real_ocr_text_engine_confidence_lines_and_boxes_exact(monkeypatch, borrow):
    try:
        font = ImageFont.truetype(r"C:\Windows\Fonts\segoeui.ttf", 46)
    except OSError:
        pytest.skip("test font unavailable")
    im = Image.new("RGB", (1600, 750), "white")
    draw = ImageDraw.Draw(im)
    draw.text((40, 100), "Synthetic invoice 21984. Project Amber.", fill="black", font=font)
    draw.text((55, 190), "Independent testing / Document search", fill="navy", font=font)
    stamp = im.tobytes()
    monkeypatch.setenv("AUTOFIND_BORROW_WINDOWS_OCR_RGB", borrow)
    monkeypatch.setenv("AUTOFIND_BORROW_RGB_IMAGES", borrow)
    monkeypatch.setenv("AUTOFIND_DIRECT_WINDOWS_OCR", "0")
    original = ocr_page(im, languages_hint="eng", preferred="windows-ocr", cjk=False)
    monkeypatch.setenv("AUTOFIND_DIRECT_WINDOWS_OCR", "1")
    with patch("core.ocr.engine._recognize_bytes", side_effect=AssertionError("unexpected PNG fallback")):
        direct = ocr_page(im, languages_hint="eng", preferred="windows-ocr", cjk=False)
    assert direct.text and direct.boxes
    assert result_dict(direct) == result_dict(original)
    assert im.tobytes() == stamp


@pytest.mark.skipif(sys.platform != "win32", reason="requires WinRT")
def test_recognition_failure_does_not_run_recognizer_twice(monkeypatch):
    pytest.importorskip("winrt.windows.graphics.imaging")
    monkeypatch.setenv("AUTOFIND_DIRECT_WINDOWS_OCR", "1")
    im = Image.new("RGB", (43, 19), (1, 2, 3))
    calls = []

    async def fail_once(_engine, bitmap):
        calls.append(_bitmap_facts(bitmap))
        raise RuntimeError("recognizer unavailable")

    with (patch.object(WindowsOcr, "_get_engine", return_value=object()),
          patch("core.ocr.engine._read_bitmap", fail_once),
          patch("core.ocr.engine._recognize_bytes", side_effect=AssertionError("duplicate attempt"))):
        with pytest.raises(RuntimeError, match="recognizer unavailable"):
            WindowsOcr().recognize(im)
    assert len(calls) == 1
