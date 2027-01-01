"""Optional streaming minimal PDF extraction retains historical text."""
from __future__ import annotations

import random
import sys
import zlib
from unittest.mock import patch

from core.extract import pdf


def test_streamed_operators_match_eager_text_across_groups(monkeypatch):
    rng = random.Random(74)
    pieces = (b"(ordinary text)", b"(escape\\040text)", b"<41 42 3>",
              b"Td", b"ET", b"T*", b"TD", b"Tj", b"TJ", b"(\\8)",
              b"(space   space\\t)", b"<A>", b"<F0FF00>", b"(\xff)")
    content = b" ".join(rng.choices(pieces, k=180000))
    assert len(content) >= 1024 * 1024
    monkeypatch.delenv("AUTOFIND_STREAM_PDF_FALLBACK", raising=False)
    expected = pdf._content_text(content)
    monkeypatch.setenv("AUTOFIND_STREAM_PDF_FALLBACK", "1")
    assert pdf._content_text(content) == expected


def test_default_and_small_stream_still_use_findall(monkeypatch):
    original = pdf.PIECE_RE
    calls = []

    class TrackingRegex:
        def findall(self, content):
            calls.append("eager")
            return original.findall(content)

        def finditer(self, content):
            calls.append("stream")
            return original.finditer(content)

    monkeypatch.setattr(pdf, "PIECE_RE", TrackingRegex())
    monkeypatch.delenv("AUTOFIND_STREAM_PDF_FALLBACK", raising=False)
    large = b"x" * (1024 * 1024) + b"(text) Tj ET"
    assert pdf._content_text(large) == "text"
    monkeypatch.setenv("AUTOFIND_STREAM_PDF_FALLBACK", "1")
    assert pdf._content_text(b"(text) Tj ET") == "text"
    assert pdf._content_text(large) == "text"
    assert calls == ["eager", "eager", "stream"]


def test_actual_fallback_pdf_dispatch_is_exact(tmp_path, monkeypatch):
    path = tmp_path / "dense.pdf"
    content = b"BT " + b"(Invoice sample) Tj 0 -12 Td <4142> Tj ET " * 40000
    path.write_bytes(b"%PDF-1.4\nstream\n" + zlib.compress(content) + b"\nendstream\n")
    with patch.dict(sys.modules, {"pymupdf": None, "pypdf": None}):
        monkeypatch.setenv("AUTOFIND_STREAM_PDF_FALLBACK", "0")
        expected = pdf.extract_pdf(path, ocr=False)
        monkeypatch.setenv("AUTOFIND_STREAM_PDF_FALLBACK", "1")
        assert pdf.extract_pdf(path, ocr=False) == expected
        assert "Invoice sample" in expected and "AB" in expected
