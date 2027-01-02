from __future__ import annotations

from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw, ImageFont

from core import ocr
from core.ocr.engine import OcrResult, WindowsOcr


class Bitmap:
    def __init__(self):
        self.closed = 0

    def close(self):
        self.closed += 1


def configure(monkeypatch, engines):
    monkeypatch.setenv("AUTOFIND_DIRECT_WINDOWS_OCR", "1")
    monkeypatch.setenv("AUTOFIND_SHARE_WINDOWS_OCR_BITMAP", "1")
    monkeypatch.setattr(ocr, "_cached", lambda *_: engines)


def test_two_packs_share_only_the_same_live_bitmap(monkeypatch):
    engines = [WindowsOcr("ru"), WindowsOcr("en-US")]
    configure(monkeypatch, engines)
    bitmap = Bitmap()
    results = [OcrResult("", "windows-ocr"), OcrResult("invoice 0123456789", "windows-ocr")]
    inputs = []
    def read(self, bm):
        assert bm is bitmap and not bm.closed
        inputs.append(self.language)
        return results[len(inputs) - 1]
    with (patch.object(ocr, "_direct_ocr_bitmap", return_value=bitmap) as direct,
          patch.object(WindowsOcr, "_recognize_shared_bitmap", read),
          patch.object(ocr, "_run", side_effect=AssertionError("unexpected fallback"))):
        assert ocr.ocr_page(Image.new("RGB", (900, 600)), cjk=False) == results[1]
    assert inputs == ["ru", "en-US"] and direct.call_count == 1 and bitmap.closed == 1


def test_exceptions_close_shared_bitmap_and_next_pack_uses_old_path(monkeypatch):
    engines = [WindowsOcr("ru"), WindowsOcr("en-US")]
    configure(monkeypatch, engines)
    bitmap = Bitmap()
    fallback = OcrResult("invoice 0123456789", "windows-ocr")
    with (patch.object(ocr, "_direct_ocr_bitmap", return_value=bitmap),
          patch.object(WindowsOcr, "_recognize_shared_bitmap", side_effect=RuntimeError("fixture")) as read,
          patch.object(ocr, "_run", return_value=fallback) as old):
        assert ocr.ocr_page(Image.new("RGB", (900, 600)), cjk=False) == fallback
    assert bitmap.closed == 1 and read.call_count == 1 and old.call_count == 1
    assert old.call_args.args[0] is engines[1]


@pytest.mark.parametrize("bitmap_failed", [False, True])
def test_no_bitmap_or_single_engine_keeps_legacy_route(monkeypatch, bitmap_failed):
    engines = [WindowsOcr("ru"), WindowsOcr("en-US")]
    configure(monkeypatch, engines)
    failure = RuntimeError("unsupported projection") if bitmap_failed else None
    with (patch.object(ocr, "_direct_ocr_bitmap", return_value=None, side_effect=failure) as direct,
          patch.object(ocr, "_prepare", wraps=ocr._prepare) as prep,
          patch.object(WindowsOcr, "recognize", return_value=OcrResult("", "windows-ocr")) as old):
        ocr.ocr_page(Image.new("RGB", (900, 600)), cjk=False)
    assert direct.call_count == 1 and old.call_count == 2 and prep.call_count == 2
    configure(monkeypatch, engines[:1])
    with (patch.object(ocr, "_direct_ocr_bitmap", side_effect=AssertionError("unnecessary prepare")),
          patch.object(ocr, "_run", return_value=OcrResult("", "windows-ocr")) as old):
        ocr.ocr_page(Image.new("RGB", (900, 600)), cjk=False)
    assert old.call_count == 1


@pytest.mark.parametrize("size", [(1920, 1080), (600, 240)])
def test_real_two_pack_ocr_full_payload_and_original_pixels(monkeypatch, size):
    engines = [WindowsOcr("ru"), WindowsOcr("en-US")]
    if not all(engine.available() for engine in engines):
        pytest.skip("requires installed ru/en Windows OCR packs")
    try:
        font = ImageFont.truetype(r"C:\Windows\Fonts\segoeui.ttf", 36)
    except OSError:
        pytest.skip("test font unavailable")
    configure(monkeypatch, engines)
    monkeypatch.setattr(ocr.script, "looks_unread", lambda *_: True)  # exercise both real packs
    im = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(im)
    draw.text((25, 30), "Invoice 81234", fill="black", font=font)
    draw.text((25, 88), "Тест документа", fill="navy", font=font)
    stamp = im.tobytes()
    monkeypatch.setenv("AUTOFIND_SHARE_WINDOWS_OCR_BITMAP", "0")
    original = ocr.ocr_page(im, cjk=False)
    monkeypatch.setenv("AUTOFIND_SHARE_WINDOWS_OCR_BITMAP", "1")
    with patch.object(ocr, "_direct_ocr_bitmap", wraps=ocr._direct_ocr_bitmap) as direct:
        shared = ocr.ocr_page(im, cjk=False)
    assert original.text and original.boxes and ocr.result_dict(shared) == ocr.result_dict(original)
    assert direct.call_count == 1 and im.tobytes() == stamp
