"""DOCX row streaming retains the original outer-table publication semantics."""
from __future__ import annotations

import zipfile

import pytest

from core.extract import docx, office

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


@pytest.fixture(autouse=True)
def enable_small_fixture_streaming(monkeypatch):
    monkeypatch.setattr(docx, "_STREAM_DOCX_TABLE_MIN_BYTES", 0)


def _p(text):
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


def _cell(body):
    return f"<w:tc>{body}</w:tc>"


def _row(*cells):
    return "<w:tr>" + "".join(_cell(cell) for cell in cells) + "</w:tr>"


def _document(body):
    return f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'


def _write(path, body):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", body)


def test_nested_tables_wrappers_empty_cells_and_order(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.docx"
    nested = "<w:tbl>" + _row(_p("nested not direct")) + "</w:tbl>"
    table = ("<w:tbl><w:tblPr/>" + _row(_p("left") + nested + _p("\u0421\u0447\u0435\u0442"),
              _p(""), _p("\u6c49\u5b57"))
             + "<w:customXml>" + _row(_p("wrapped not direct")) + "</w:customXml>"
             + _row(_p(""), _p(""))
             + _row(_p("second"), _p("right")) + "</w:tbl>")
    second = "<w:tbl>" + _row(_p("last row")) + "</w:tbl>"
    _write(path, _document(_p("before") + table + _p("between") + second + _p("after")))
    monkeypatch.setenv("AUTOFIND_STREAM_DOCX_TABLES", "0")
    expected = docx._extract_via_zip(path)
    assert expected == "before\nleft \u0421\u0447\u0435\u0442 |  | \u6c49\u5b57\nsecond | right\nbetween\nlast row\nafter"
    monkeypatch.setenv("AUTOFIND_STREAM_DOCX_TABLES", "1")
    assert docx._extract_via_zip(path) == expected
    path.unlink()


@pytest.mark.parametrize("event_cap", [2, 10, 20, 35, 54, 100000])
def test_pending_rows_not_published_until_outer_table_closes(tmp_path, monkeypatch, event_cap):
    path = tmp_path / "budget.docx"
    body = _p("before") + "<w:tbl>" + _row(_p("row1")) + _row(_p("row2")) + "</w:tbl>" + _p("after")
    _write(path, _document(body))
    monkeypatch.setattr(office, "MAX_XML_EVENTS", event_cap)
    monkeypatch.setenv("AUTOFIND_STREAM_DOCX_TABLES", "0")
    expected = docx._extract_via_zip(path)
    monkeypatch.setenv("AUTOFIND_STREAM_DOCX_TABLES", "1")
    assert docx._extract_via_zip(path) == expected


def test_malformed_incomplete_table_keeps_previous_complete_table_only(tmp_path, monkeypatch):
    path = tmp_path / "partial.docx"
    body = (_p("before") + "<w:tbl>" + _row(_p("complete")) + "</w:tbl>"
            + _p("middle") + "<w:tbl>" + _row(_p("uncommitted")))
    # Deliberately omit the outer table/document closing tags.
    _write(path, f'<w:document xmlns:w="{W}"><w:body>{body}')
    for mode in ("0", "1"):
        monkeypatch.setenv("AUTOFIND_STREAM_DOCX_TABLES", mode)
        assert docx._extract_via_zip(path) == "before\ncomplete\nmiddle"


def test_completed_outer_rows_are_detached_before_table_end(tmp_path, monkeypatch):
    path = tmp_path / "rows.docx"
    _write(path, _document("<w:tbl>" + "".join(_row(_p(str(i))) for i in range(50)) + "</w:tbl>"))
    original = docx.xml_events
    observed = []

    def spy(*args, **kwargs):
        for event, elem in original(*args, **kwargs):
            if event == "end" and elem.tag == f"{docx.W}tbl":
                observed.append(len(elem.findall(f"{docx.W}tr")))
            yield event, elem

    monkeypatch.setattr(docx, "xml_events", spy)
    outputs = []
    for mode in ("0", "1"):
        monkeypatch.setenv("AUTOFIND_STREAM_DOCX_TABLES", mode)
        outputs.append(docx._extract_via_zip(path))
    assert outputs[0] == outputs[1]
    assert observed == [50, 0]
