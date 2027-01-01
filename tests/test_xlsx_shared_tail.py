"""Already-full shared string table skips assembly but not XML/event work."""
from __future__ import annotations

import zipfile
from types import SimpleNamespace
from unittest.mock import patch

from core.extract import office

S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def test_shared_tail_does_not_assemble_discarded_items_or_skip_events(tmp_path):
    path = tmp_path / "sample.xlsx"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/sharedStrings.xml", f'<sst xmlns="{S}"/>')
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{S}"/>')
    assembled = []
    cleared = []
    events = []
    class Item:
        tag = office.S_SI
        def __init__(self, number):
            self.number = number
        def iter(self, tag):
            assert tag == office.S_T
            assembled.append(self.number)
            yield SimpleNamespace(text=f"text{self.number}")
        def clear(self):
            cleared.append(self.number)
    def xml_events(archive, name, budget, *, detach_cleared=None):
        if name == "xl/sharedStrings.xml":
            assert detach_cleared == office.S_SI
            for i in range(10):
                events.append(i)
                yield "end", Item(i)
    with patch.object(office, "MAX_SHARED_STRINGS", 3), patch.object(office, "xml_events", xml_events):
        assert office.extract_xlsx(path) == ""
    assert assembled == [0, 1, 2]
    assert cleared == events == list(range(10))


def test_count_cap_does_not_end_xml_budget_accounting(tmp_path):
    path = tmp_path / "sample.xlsx"
    with zipfile.ZipFile(path, "w") as z:
        strings = "".join(f"<si><t>string{i}</t></si>" for i in range(100))
        z.writestr("xl/sharedStrings.xml", f'<sst xmlns="{S}">{strings}</sst>')
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{S}"><sheetData><row><c t="s"><v>0</v></c></row></sheetData></worksheet>')
    with patch.object(office, "MAX_SHARED_STRINGS", 1):
        assert office.extract_xlsx(path) == "string0"
        with patch.object(office, "MAX_XML_EVENTS", 15):
            assert office.extract_xlsx(path) == ""


def test_byte_cap_still_allows_later_short_values(tmp_path):
    path = tmp_path / "sample.xlsx"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/sharedStrings.xml", f'<sst xmlns="{S}"><si><t>1234567890</t></si><si><t>a</t></si><si><t>b</t></si></sst>')
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{S}"><sheetData><row><c t="s"><v>0</v></c><c t="s"><v>1</v></c><c t="s"><v>2</v></c></row></sheetData></worksheet>')
    with patch.object(office, "MAX_SHARED_STRINGS", 2), patch.object(office, "MAX_SHARED_STRING_BYTES", 2):
        assert office.extract_xlsx(path) == " | a | b"
