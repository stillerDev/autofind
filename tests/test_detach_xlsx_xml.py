"""Large XLSX parser unlinks only consumed nodes with unchanged budgets."""
from __future__ import annotations

import zipfile

import pytest

from core.extract import office

S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def test_xml_event_budget_and_consumed_node_detachment(tmp_path, monkeypatch):
    path = tmp_path / "table.xlsx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", f'<sst xmlns="{S}">' +
                         "".join(f"<si><t>item{i}</t></si>" for i in range(90)) + "</sst>")
    monkeypatch.setattr(office, "_DETACH_XLSX_MIN_BYTES", 0)
    outcomes = []
    for mode in ("0", "1"):
        monkeypatch.setenv("AUTOFIND_DETACH_XLSX_XML", mode)
        budget = office.Budget()
        seen = []
        with zipfile.ZipFile(path) as archive:
            for event, elem in office.xml_events(archive, "xl/sharedStrings.xml", budget,
                                                  detach_cleared=office.S_SI):
                assert event == "end"
                if elem.tag == office.S_SI:
                    seen.append("".join(node.text or "" for node in elem.iter(office.S_T)))
                    elem.clear()
                if elem.tag.endswith("}sst"):
                    shell_count = len(elem)
        outcomes.append((budget.events, budget.bytes, seen, shell_count))
    assert outcomes[0][:3] == outcomes[1][:3]
    assert outcomes[0][3] == 90
    assert outcomes[1][3] == 0


@pytest.mark.parametrize("event_cap", [2_000_000, 20, 42])
def test_rich_strings_empty_cells_and_budget_truncation(tmp_path, monkeypatch, event_cap):
    path = tmp_path / "rich.xlsx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", f'<sst xmlns="{S}">\n'
                         '<si><r><t>\u0421\u0447\u0435\u0442 </t></r><r><t>\u6c49\u5b57</t></r></si>\n'
                         '<si><t></t></si>\n<si><t>one</t></si>\n'
                         '<si><t>discarded-long-value</t></si>\n</sst>')
        archive.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{S}"><sheetData>\n'
                         '<row><c t="s"><v>0</v></c><c t="s"><v>1</v></c><c t="s"><v>2</v></c></row>\n'
                         '<row><c t="inlineStr"><is><r><t>inline </t></r><r><t>text</t></r></is></c>'
                         '<c t="s"><v>9</v></c><c><v>42</v></c></row>\n'
                         '<row><c t="s"><v>3</v></c></row></sheetData></worksheet>')
        archive.writestr("xl/worksheets/sheet2.xml", f'<worksheet xmlns="{S}"><sheetData>'
                         '<row><c><v>last</v></c></row></sheetData></worksheet>')
    monkeypatch.setattr(office, "_DETACH_XLSX_MIN_BYTES", 0)
    monkeypatch.setattr(office, "MAX_SHARED_STRINGS", 3)
    monkeypatch.setattr(office, "MAX_SHEET_ROWS", 2)
    monkeypatch.setattr(office, "MAX_XML_EVENTS", event_cap)
    monkeypatch.setenv("AUTOFIND_DETACH_XLSX_XML", "0")
    expected = office.extract_xlsx(path)
    monkeypatch.setenv("AUTOFIND_DETACH_XLSX_XML", "1")
    assert office.extract_xlsx(path) == expected
    if event_cap == 2_000_000:
        assert expected == "\u0421\u0447\u0435\u0442 \u6c49\u5b57 |  | one\ninline text |  | 42\nlast"


def test_byte_cap_can_admit_shorter_later_strings_and_malformed_member(tmp_path, monkeypatch):
    path = tmp_path / "partial.xlsx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", f'<sst xmlns="{S}">'
                         "<si><t>wide</t></si><si><t>ok</t></si><si><t>x</t></si><broken>")
        archive.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{S}"><sheetData>'
                         '<row><c t="s"><v>0</v></c><c t="s"><v>1</v></c><c t="s"><v>2</v></c></row>'
                         "</sheetData></worksheet>")
    monkeypatch.setattr(office, "_DETACH_XLSX_MIN_BYTES", 0)
    monkeypatch.setattr(office, "MAX_SHARED_STRING_BYTES", 3)
    for mode in ("0", "1"):
        monkeypatch.setenv("AUTOFIND_DETACH_XLSX_XML", mode)
        assert office.extract_xlsx(path) == " | ok | x"
