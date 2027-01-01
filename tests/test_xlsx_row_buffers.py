"""Large workbook row buffering preserves original text and budget boundaries."""
from __future__ import annotations

import zipfile
from unittest.mock import patch

import pytest

from core.extract import office

S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _rows(values):
    return "".join(f'<row><c t="inlineStr"><is><t>{value}</t></is></c><c><v>42</v></c></row>'
                   for value in values)


@pytest.mark.parametrize("detach", ["0", "1"])
@pytest.mark.parametrize("cap", [18, 50, 90, 2_000_000])
def test_xlsx_row_bytes_preserve_partial_sheets_and_caps(tmp_path, monkeypatch, detach, cap):
    path = tmp_path / "rows.xlsx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/worksheets/sheet10.xml", f'<worksheet xmlns="{S}"><sheetData>' +
                         _rows(["tail", "  space  ", "x&amp;y"]) + "</sheetData></worksheet>")
        archive.writestr("xl/worksheets/sheet2.xml", f'<worksheet xmlns="{S}"><sheetData>' +
                         _rows(["first", "second", "&#x4e2d;&#x1f600;", "late" * 200, "end"]) +
                         "<row><broken>")
    monkeypatch.setenv("AUTOFIND_DETACH_XLSX_XML", detach)
    monkeypatch.setattr(office, "_DETACH_XLSX_MIN_BYTES", 0)
    monkeypatch.setattr(office, "MAX_XML_EVENTS", cap)
    monkeypatch.setattr(office, "MAX_SHEET_ROWS", 4)
    with monkeypatch.context() as legacy:
        legacy.setattr(office, "_XLSX_ROW_BATCH_ROWS", 10**9)
        expected = office.extract_xlsx(path)
    monkeypatch.setattr(office, "_XLSX_ROW_BATCH_ROWS", 2)
    monkeypatch.setattr(office, "_XLSX_ROW_BATCH_CHARS", 64)
    assert office.extract_xlsx(path) == expected


def test_xlsx_dense_initial_wide_cells_stay_on_original_path(tmp_path, monkeypatch):
    path = tmp_path / "wide.xlsx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{S}"><sheetData>' +
                         _rows(["&#x4e2d;" * 20] * 5) + "</sheetData></worksheet>")
    with monkeypatch.context() as legacy:
        legacy.setattr(office, "_XLSX_ROW_BATCH_ROWS", 10**9)
        expected = office.extract_xlsx(path)
    monkeypatch.setattr(office, "_XLSX_ROW_BATCH_ROWS", 2)
    for char_cap in (16, 1024):
        monkeypatch.setattr(office, "_XLSX_ROW_BATCH_CHARS", char_cap)
        with patch.object(office, "_append_xlsx_rows", side_effect=AssertionError("wide rows streamed")):
            assert office.extract_xlsx(path) == expected


def test_xlsx_byte_batches_keep_embedded_newlines_and_late_oversized_row(tmp_path, monkeypatch):
    path = tmp_path / "rows.xlsx"
    values = ["a", "b", "&#x1f600;" * 80 + "\ninner", " ", "tail  "]
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{S}"><sheetData>' +
                         _rows(values) + "</sheetData></worksheet>")
    with monkeypatch.context() as legacy:
        legacy.setattr(office, "_XLSX_ROW_BATCH_ROWS", 10**9)
        expected = office.extract_xlsx(path)
    monkeypatch.setattr(office, "_XLSX_ROW_BATCH_ROWS", 2)
    monkeypatch.setattr(office, "_XLSX_ROW_BATCH_CHARS", 16)
    with patch.object(office, "_append_xlsx_rows", wraps=office._append_xlsx_rows) as flush:
        assert office.extract_xlsx(path) == expected
        assert flush.call_count >= 2
