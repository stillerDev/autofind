"""Borrow unchanged base RGB only for the pinned Windows OCR encoder."""
from __future__ import annotations

import io
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw, ImageFont

from core.ocr import _run, ocr_page, result_dict
from core.ocr.engine import OcrResult, WindowsOcr, _borrow_windows_rgb


@pytest.mark.skipif(Image.__version__ != "12.0.0", reason="pinned Pillow path")
def test_detached_wrapper_preserves_png_bytes_and_source(monkeypatch):
    monkeypatch.setenv("AUTOFIND_BORROW_WINDOWS_OCR_RGB", "1")
    image = Image.new("RGB", (1400, 900), (42, 75, 110))
    ImageDraw.Draw(image).rectangle((30, 50, 900, 500), fill="white")
    image.info["dpi"] = (96, 96)
    exif = Image.Exif()
    exif[274] = 6  # captured device orientation must not rotate either path
    image.info["exif"] = exif.tobytes()
    before = image.tobytes(), image.info.copy()
    wrapper = _borrow_windows_rgb(image)
    assert wrapper is not None and wrapper is not image and wrapper.im is image.im
    a, b = io.BytesIO(), io.BytesIO()
    image.convert("RGB").save(a, format="PNG")
    wrapper.save(b, format="PNG")
    assert a.getvalue() == b.getvalue()
    assert (image.tobytes(), image.info) == before
    assert not hasattr(image, "encoderinfo")
    wrapper.close()
    assert (image.tobytes(), image.info) == before
    with patch.object(WindowsOcr, "recognize", return_value=OcrResult("test", "windows-ocr")) as recognize:
        assert _run(WindowsOcr(), image, True).text == "test"
        prepared = recognize.call_args.args[0]
        assert prepared is not image and prepared.im is image.im
    monkeypatch.setenv("AUTOFIND_BORROW_WINDOWS_OCR_RGB", "0")
    assert _borrow_windows_rgb(image) is None


def _sample_png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (1400, 900)).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.skipif(Image.__version__ != "12.0.0", reason="pinned Pillow path")
def test_conservative_fallbacks(monkeypatch):
    monkeypatch.setenv("AUTOFIND_BORROW_WINDOWS_OCR_RGB", "1")
    image = Image.new("RGB", (1000, 1100), "white")  # actual resize needed
    with patch.object(WindowsOcr, "recognize", return_value=OcrResult("test", "windows-ocr")) as recognize:
        _run(WindowsOcr(), image, True)
        assert recognize.call_args.args[0].size == (1100, 1210)
        assert recognize.call_args.args[0].im is not image.im
    assert _borrow_windows_rgb(Image.new("RGBA", (1400, 900))) is None
    assert _borrow_windows_rgb(Image.new("L", (1400, 900))) is None
    with io.BytesIO(_sample_png()) as handle, Image.open(handle) as decoder:
        assert _borrow_windows_rgb(decoder) is None
    assert _borrow_windows_rgb(Image.new("RGB", (10, 10))) is None
    large = Image.new("RGB", (1400, 900))
    large.info["transparency"] = (0, 0, 0)
    assert _borrow_windows_rgb(large) is None
    large.info.clear()
    monkeypatch.setattr(Image, "__version__", "other")
    assert _borrow_windows_rgb(large) is None


def test_custom_engine_keeps_independent_pixels(monkeypatch):
    monkeypatch.setenv("AUTOFIND_BORROW_WINDOWS_OCR_RGB", "1")
    image = Image.new("RGB", (1400, 900), "white")

    class MutatingWindows(WindowsOcr):
        def recognize(self, prepared):
            prepared.putpixel((0, 0), (0, 0, 0))
            return OcrResult("test", "custom")

    assert _run(MutatingWindows(), image, True).text == "test"
    assert image.getpixel((0, 0)) == (255, 255, 255)

    class UnrelatedEngine:
        preprocess_mode = "rgb"

        def recognize(self, prepared):
            prepared.putpixel((0, 0), (0, 0, 0))
            return OcrResult("test", "unrelated")

    assert _run(UnrelatedEngine(), image, True).text == "test"
    assert image.getpixel((0, 0)) == (255, 255, 255)


@pytest.mark.skipif(Image.__version__ != "12.0.0", reason="pinned Pillow path")
def test_failed_winrt_recognition_leaves_original_usable(monkeypatch):
    monkeypatch.setenv("AUTOFIND_DIRECT_WINDOWS_OCR", "0")  # exercise the legacy encoded transfer
    monkeypatch.setenv("AUTOFIND_BORROW_WINDOWS_OCR_RGB", "1")
    image = Image.new("RGB", (1400, 900), "white")
    original = image.tobytes()

    async def fail(engine, data):
        assert data.startswith(b"\x89PNG")
        raise RuntimeError("synthetic WinRT failure")

    with (patch.object(WindowsOcr, "_get_engine", return_value=object()),
          patch("core.ocr.engine._recognize_bytes", fail)):
        assert _run(WindowsOcr(), image, True) is None
    assert image.tobytes() == original


@pytest.mark.skipif(not WindowsOcr().available(), reason="Windows OCR unavailable")
def test_real_winrt_text_and_boxes_match(monkeypatch):
    try:
        font = ImageFont.truetype(r"C:\Windows\Fonts\segoeui.ttf", 58)
    except OSError:
        pytest.skip("Windows test font unavailable")
    image = Image.new("RGB", (2000, 1000), "white")
    draw = ImageDraw.Draw(image)
    draw.text((40, 100), "Synthetic invoice report 12345", font=font, fill="black")
    draw.text((40, 200), "Customer Alpha amount 67890", font=font, fill="black")
    before = image.tobytes()
    monkeypatch.setenv("AUTOFIND_BORROW_WINDOWS_OCR_RGB", "0")
    a = ocr_page(image, languages_hint="eng", preferred="windows-ocr", cjk=False)
    monkeypatch.setenv("AUTOFIND_BORROW_WINDOWS_OCR_RGB", "1")
    b = ocr_page(image, languages_hint="eng", preferred="windows-ocr", cjk=False)
    assert a.text and result_dict(a) == result_dict(b)
    assert image.tobytes() == before
