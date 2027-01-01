import pytest

from core.extract import docx as extract


@pytest.fixture
def document_file(tmp_path):
    docx = pytest.importorskip("docx")
    document = docx.Document()
    document.add_paragraph("before")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "first cell"
    table.cell(0, 1).text = "second cell"
    document.add_paragraph("after")
    path = tmp_path / "fixture.docx"
    document.save(path)
    assert not extract._needs_bounded_path(path)
    return path


def test_docx_dependency_preserves_body_order_like_fallback(document_file):
    expected = "before\nfirst cell | second cell\nafter"
    assert extract._extract_via_zip(document_file) == expected
    assert extract.extract_docx(document_file) == expected


def test_docx_line_cap_keeps_earlier_table_not_later_paragraph(document_file, monkeypatch):
    monkeypatch.setattr(extract, "MAX_DOCX_LINES", 2)
    assert extract.extract_docx(document_file) == "before\nfirst cell | second cell"
