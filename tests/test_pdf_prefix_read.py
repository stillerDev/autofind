"""Minimal PDF fallback uses a bounded allocation hint, not a smaller read cap."""
from __future__ import annotations

import sys
import zlib
from unittest.mock import patch

from core.extract import pdf, prefix


def test_fallback_prefix_keeps_exact_capped_streams(tmp_path):
    path = tmp_path / "sample.pdf"
    stream = zlib.compress(b"BT (ordinary text) Tj ET")
    block = b"stream\n" + stream + b"\nendstream\n"
    path.write_bytes(b"%PDF-1.4\n" + block + b" " * 65000 + block * 200)

    def legacy(path, max_bytes):
        with open(path, "rb") as handle:
            return handle.read(max_bytes)

    with patch.dict(sys.modules, {"pymupdf": None, "pypdf": None}):
        for cap in (-1, 0, 100, 65536, 65537, 70000, pdf.MAX_PDF_FALLBACK_BYTES * 2):
            with patch.object(pdf, "read_prefix", legacy):
                expected = pdf.extract_pdf(path, cap, ocr=False)
            assert pdf.extract_pdf(path, cap, ocr=False) == expected


def test_small_fallback_pdf_does_not_request_full_cap(tmp_path):
    path = tmp_path / "small.pdf"
    path.write_bytes(b"%PDF-1.4\nstream\nBT (Invoice sample) Tj ET\nendstream\n")
    requests = []

    class TrackingFile:
        def __enter__(self):
            self.handle = path.open("rb")
            return self

        def __exit__(self, *args):
            self.handle.close()

        def fileno(self):
            return self.handle.fileno()

        def read(self, n):
            requests.append(n)
            return self.handle.read(n)

    with patch.dict(sys.modules, {"pymupdf": None, "pypdf": None}):
        with patch.object(prefix, "open", return_value=TrackingFile(), create=True):
            assert pdf.extract_pdf(path, ocr=False) == "Invoice sample"
    assert requests == [65536]


def test_missing_fallback_pdf_remains_empty(tmp_path):
    with patch.dict(sys.modules, {"pymupdf": None, "pypdf": None}):
        assert pdf.extract_pdf(tmp_path / "absent.pdf", ocr=False) == ""
