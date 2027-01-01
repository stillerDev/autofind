"""Merged DOCX grid positions keep every repetition with one text assembly."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.extract import docx as extract_docx


def test_repeated_same_cell_object_is_read_once_but_emitted_each_time():
    class Cell:
        def __init__(self, value):
            self.value = value
            self.reads = 0
        @property
        def text(self):
            self.reads += 1
            return self.value
    a, b, same_value = Cell(" a "), Cell(""), Cell(" a ")
    row = SimpleNamespace(cells=(a, a, a, b, b, same_value, same_value))
    assert extract_docx._row_texts(row) == ["a", "a", "a", "", "", "a", "a"]
    assert (a.reads, b.reads, same_value.reads) == (1, 1, 1)
    assert extract_docx._row_texts(SimpleNamespace(cells=())) == []


def test_actual_docx_horizontal_vertical_merges_and_line_cap(tmp_path):
    docx = pytest.importorskip("docx")
    path = tmp_path / "sample.docx"
    doc = docx.Document()
    doc.add_paragraph("First paragraph")
    table = doc.add_table(rows=4, cols=5)
    title = table.cell(0, 0).merge(table.cell(0, 4))
    title.text = "Merged heading\twith\nlines"
    vertical = table.cell(1, 0).merge(table.cell(3, 0))
    vertical.text = "Vertical text"
    combined = table.cell(1, 1).merge(table.cell(2, 3))
    combined.text = "Grid merge"
    table.cell(3, 4).text = "last cell"
    doc.add_paragraph("Last paragraph")
    doc.save(path)
    assert not extract_docx._needs_bounded_path(path)
    def baseline(row):
        return [cell.text.strip() for cell in row.cells]
    for cap in (0, 1, 3, 4, 100000):
        with patch.object(extract_docx, "MAX_DOCX_LINES", cap):
            with patch.object(extract_docx, "_row_texts", baseline):
                expected = extract_docx.extract_docx(path)
            actual = extract_docx.extract_docx(path)
            assert actual == expected
    assert actual.count("Merged heading") == 5
    assert actual.count("Vertical text") == 3
    assert actual.count("Grid merge") == 6
