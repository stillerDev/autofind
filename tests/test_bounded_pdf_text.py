import sys
from types import SimpleNamespace

import pytest

from core.extract import pdf


class Page:
    def __init__(self, value):
        self.value = value
        self.visited = 0

    def get_text(self, _):
        self.visited += 1
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


class Document(list):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_bounded_text_prefix_keeps_exact_separators_trimming_and_full_count():
    pages = [Page(""), Page("  first \n"), Page("\u2003\n"), Page("漢字😀 " * 100), Page("tail"), Page("\t")]
    expected = "\n".join(page.value.strip() for page in pages if page.value.strip())
    for cap in (0, 1, 5, 6, 12, 49, 50, 51, 100, len(expected), len(expected)+20):
        text, total = pdf._bounded_pdf_text(pages, cap)
        assert text == expected[:max(cap, pdf.SCANNED_TEXT_CHARS)]
        assert total == len(expected)
    assert all(page.visited == 11 for page in pages)


@pytest.mark.parametrize("cap", [0, 1, 5, 49, 50, 100, 1000, -1])
@pytest.mark.parametrize("raw", [["  ", " 123 ", "abc"], ["prefix " * 100, "tail " * 100], ["", "\t"]])
@pytest.mark.parametrize("ocr", [False, True])
def test_pdf_full_result_exact_with_scanned_marker_and_ocr(tmp_path, monkeypatch, cap, raw, ocr):
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"not a real PDF")
    document = Document(Page(x) for x in raw)
    monkeypatch.setitem(sys.modules, "pymupdf", SimpleNamespace(open=lambda _: document))
    monkeypatch.setitem(sys.modules, "pypdf", SimpleNamespace(PdfReader=lambda _: SimpleNamespace(pages=[])))
    monkeypatch.setattr(pdf, "_ocr_scanned", lambda *args: ("recognized text from scanned page", False))
    monkeypatch.setenv("AUTOFIND_BOUNDED_PDF_TEXT", "0")
    expected = pdf.extract_pdf(path, cap, ocr=ocr)
    monkeypatch.setenv("AUTOFIND_BOUNDED_PDF_TEXT", "1")
    assert pdf.extract_pdf(path, cap, ocr=ocr) == expected


def test_late_page_error_still_falls_back_instead_of_returning_partial_prefix(tmp_path, monkeypatch):
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"mock PDF")
    late = Page(RuntimeError("late page failure"))
    document = Document([Page("prefix" * 10000), late])
    monkeypatch.setitem(sys.modules, "pymupdf", SimpleNamespace(open=lambda _: document))
    monkeypatch.setitem(sys.modules, "pypdf", SimpleNamespace(PdfReader=lambda _: SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda: "fallback text")])) )
    monkeypatch.setenv("AUTOFIND_BOUNDED_PDF_TEXT", "1")
    assert pdf.extract_pdf(path, 10, ocr=False) == "fallback text"
    assert late.visited == 1


def test_actual_small_pdf_exact_prefix_and_untruncated_output(tmp_path, monkeypatch):
    fitz = pytest.importorskip("pymupdf")
    path = tmp_path / "actual.pdf"
    with fitz.open() as document:
        for i in range(3):
            page = document.new_page()
            page.insert_text((25, 30), f"Page {i}: real digital document text")
        document.save(path)
    for cap in (0, 30, 50, 70, 1000):
        monkeypatch.setenv("AUTOFIND_BOUNDED_PDF_TEXT", "0")
        expected = pdf.extract_pdf(path, cap, ocr=False)
        monkeypatch.setenv("AUTOFIND_BOUNDED_PDF_TEXT", "1")
        assert pdf.extract_pdf(path, cap, ocr=False) == expected
