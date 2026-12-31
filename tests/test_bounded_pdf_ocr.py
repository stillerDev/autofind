"""Bounded scanned-PDF rendering retains identical pixels, OCR and fallback."""
from __future__ import annotations

import gc
import weakref
from types import SimpleNamespace
from unittest import mock

import pytest
from PIL import Image

from core.extract import pdf
from core.ocr import OcrUnavailable

pymupdf = pytest.importorskip("pymupdf")


def test_buffer_render_is_exact_and_independent_after_pixmap_release(monkeypatch):
    with pymupdf.open() as document:
        page = document.new_page(width=1200, height=800)
        page.draw_rect(pymupdf.Rect(10, 10, 400, 300), color=(0.2, 0.6, 0.9), fill=(0.9, 0.3, 0.1))
        page.insert_text((100, 400), "Synthetic report 1234", fontsize=24)
        monkeypatch.setenv("AUTOFIND_BOUNDED_PDF_OCR", "0")
        expected = pdf._render_page(page, 1.5)
        monkeypatch.setenv("AUTOFIND_BOUNDED_PDF_OCR", "1")
        candidate = pdf._render_page(page, 1.5)
        gc.collect()
        assert candidate.size == expected.size
        assert candidate.tobytes() == expected.tobytes()
        expected.close()
        # Simulate an older Pillow decoder rejecting memoryview input.
        original = Image.frombytes

        def reject_view(mode, size, data, *args, **kwargs):
            if isinstance(data, memoryview):
                raise TypeError("synthetic older Pillow")
            return original(mode, size, data, *args, **kwargs)

        with mock.patch.object(Image, "frombytes", side_effect=reject_view) as spy:
            fallback = pdf._render_page(page, 1.5)
            assert spy.call_count == (2 if hasattr(pymupdf.Pixmap, "samples_mv") else 1)
        assert fallback.tobytes() == candidate.tobytes()
    # Both rendered buffers must remain usable when the PDF and native
    # pixmaps have been released, and independently writable.
    assert candidate.tobytes() == fallback.tobytes()
    candidate.putpixel((0, 0), (1, 2, 3))
    assert candidate.tobytes() != fallback.tobytes()


def test_old_page_released_before_rendering_next_and_no_main_global_eviction(monkeypatch):
    monkeypatch.setenv("AUTOFIND_BOUNDED_PDF_OCR", "1")
    refs = []

    def render(page, zoom):
        if refs:
            assert refs[-1]() is None
        image = Image.new("RGB", (20, 20))
        refs.append(weakref.ref(image))
        return image

    with (mock.patch("core.extract.pdf._ocr_page_cap", return_value=3),
          mock.patch("core.extract.pdf._render_page", side_effect=render),
          mock.patch("core.ocr.ocr_page", new=lambda image: SimpleNamespace(text="synthetic text")),
          mock.patch("core.extract.pdf.multiprocessing.parent_process", return_value=None),
          mock.patch.object(pymupdf.TOOLS, "store_shrink") as shrink):
        output = pdf._ocr_scanned([1, 2, 3], 500)
    assert output == ("synthetic text\n\nsynthetic text\n\nsynthetic text", False)
    assert all(ref() is None for ref in refs)
    shrink.assert_not_called()


def test_worker_cache_eviction_on_success_and_unavailable_and_failure_is_optional(monkeypatch):
    monkeypatch.setenv("AUTOFIND_BOUNDED_PDF_OCR", "1")
    with (mock.patch("core.extract.pdf._ocr_page_cap", return_value=4),
          mock.patch("core.extract.pdf._render_page",
                     side_effect=lambda *a: Image.new("RGB", (20, 20))),
          mock.patch("core.ocr.ocr_page",
                     side_effect=[SimpleNamespace(text="page"), RuntimeError("skip"),
                                  OcrUnavailable("no OCR")]),
          mock.patch("core.extract.pdf.multiprocessing.parent_process", return_value=object()),
          mock.patch.object(pymupdf.TOOLS, "store_shrink", side_effect=ValueError("old API")) as shrink):
        output = pdf._ocr_scanned([1, 2, 3, 4], 500)
    assert output == ("", True)  # Existing unavailable behavior unchanged.
    assert shrink.call_args_list == [mock.call(100)] * 3


def test_child_thread_does_not_touch_process_global_store(monkeypatch):
    monkeypatch.setenv("AUTOFIND_BOUNDED_PDF_OCR", "1")
    with (mock.patch("core.extract.pdf._ocr_page_cap", return_value=1),
          mock.patch("core.extract.pdf._render_page", new=lambda *a: Image.new("RGB", (20, 20))),
          mock.patch("core.ocr.ocr_page", new=lambda image: SimpleNamespace(text="page")),
          mock.patch("core.extract.pdf.multiprocessing.parent_process", return_value=object()),
          mock.patch("core.extract.pdf.threading.current_thread", return_value=object()),
          mock.patch.object(pymupdf.TOOLS, "store_shrink") as shrink):
        output = pdf._ocr_scanned([1], 500)
    assert output == ("page", False)
    shrink.assert_not_called()
