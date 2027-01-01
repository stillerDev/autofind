"""Zip-bomb budgets for the office extractors.

Ports of the ideas (and the constant values) behind Kensaku 1.0.17's
`office.rs` budgets: every archive member is read through a capped window and
XML work is charged to per-archive budgets. A bomb must come back as a normal
truncated document, never as a wedge or a crash — each test shrinks a constant
so the bomb is a few kilobytes on disk.
"""

from __future__ import annotations

import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from core.extract import docx as docx_module
from core.extract import extract_text, office
from core.extract.office import Budget, BudgetExhausted, _BoundedReader

A = "http://schemas.openxmlformats.org/drawingml/2006/main"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
T = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _writestr_deflated(archive: zipfile.ZipFile, name: str, blob: str | bytes) -> None:
    """A member whose declared size is far above its on-disk size: the shape
    every decompression bomb takes."""
    info = zipfile.ZipInfo(name)
    info.compress_type = zipfile.ZIP_DEFLATED
    archive.writestr(info, blob)


class BoundedReaderTests(unittest.TestCase):
    def test_read_stops_at_the_window_and_charges_the_budget(self):
        data = bytes(range(256)) * 100  # 25_600 bytes
        budget = Budget()
        reader = _BoundedReader(io.BytesIO(data), budget, 1000)
        self.assertEqual(len(reader.read(1 << 20)), 1000, "one read is capped")
        self.assertEqual(len(reader.read(1 << 20)), 0, "the window is spent")
        self.assertEqual(budget.bytes, 1000)

    def test_archive_budget_fires_when_bytes_exceed_it(self):
        data = b"x" * 5000
        budget = Budget()
        with mock.patch.object(office, "MAX_ARCHIVE_BYTES", 2000):
            reader = _BoundedReader(io.BytesIO(data), budget, 5000)
            with self.assertRaises(BudgetExhausted):
                reader.read(5000)
        # What was read before the raise stays charged, for honest accounting.
        self.assertGreaterEqual(budget.bytes, 2000)


class PptxBudgetTests(unittest.TestCase):
    def test_window_truncates_a_giant_slide(self):
        # A ~2 MB slide body compresses to a few KB on disk: the bomb shape.
        body = "".join(f"<a:p><a:r><a:t>word{i:05d} ok</a:t></a:r></a:p>" for i in range(40_000))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bomb.pptx"
            with zipfile.ZipFile(path, "w") as archive:
                _writestr_deflated(
                    archive, "ppt/slides/slide1.xml",
                    f'<?xml version="1.0"?><sld xmlns:a="{A}"><a:txBody>{body}</a:txBody></sld>',
                )
            self.assertLess(path.stat().st_size, 120_000, "the bomb compresses")
            with mock.patch.object(office, "MAX_XML_INPUT_BYTES", 4096):
                text = extract_text(path, "pptx")
        self.assertTrue(text, "a truncated slide still yields its first words")
        self.assertIn("word00000", text)
        self.assertNotIn("word39999", text, "past the window the text stops")

    def test_a_dead_slide_does_not_kill_the_deck(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deck.pptx"
            with zipfile.ZipFile(path, "w") as archive:
                _writestr_deflated(archive, "ppt/slides/slide1.xml", "<sld xmlns:a=''>oops")
                _writestr_deflated(
                    archive, "ppt/slides/slide2.xml",
                    f'<sld xmlns:a="{A}"><a:txBody><a:p><a:r><a:t>alive</a:t></a:r></a:p></a:txBody></sld>',
                )
            text = extract_text(path, "pptx")
        self.assertIn("alive", text, "the readable slide survives")


class BatchedOfficeTextTests(unittest.TestCase):
    def test_pptx_batches_preserve_run_boundaries_order_and_partial_slides(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deck.pptx"
            runs = ["  first  ", "", "  ", "second &amp; third", "\nnext", "&#x4e2d;", "tail "]
            body = "".join(f"<a:p><a:r><a:t>{run}</a:t></a:r></a:p>" for run in runs)
            with zipfile.ZipFile(path, "w") as archive:
                _writestr_deflated(archive, "ppt/slides/slide2.xml", f'<sld xmlns:a="{A}">{body}')
                _writestr_deflated(archive, "ppt/slides/slide1.xml", f'<sld xmlns:a="{A}">{body}</sld>')
                _writestr_deflated(archive, "ppt/notesSlides/notesSlide1.xml", "not selected")
            for event_cap in (7, 18, 30, 2_000_000):
                with mock.patch.object(office, "MAX_XML_EVENTS", event_cap):
                    with mock.patch.object(office, "_TEXT_BATCH_MIN_BYTES", 2**63):
                        expected = office.extract_pptx(path)
                    with mock.patch.object(office, "_TEXT_BATCH_MIN_BYTES", 0), \
                         mock.patch.object(office, "_TEXT_BATCH_RUNS", 2):
                        self.assertEqual(office.extract_pptx(path), expected)
            self.assertEqual(expected, "  first   second & third \nnext 中 tail \n  first   second & third \nnext 中 tail ")

    def test_opendocument_batches_preserve_nested_and_partial_paragraphs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.odt"
            lines = [" first ", "", "  ", "two &amp; three", "\nnext", "&#x4e2d;", "tail ",
                     "before<text:span>nested</text:span>after"]
            body = "".join(f"<text:p>{line}</text:p>" for line in lines)
            with zipfile.ZipFile(path, "w") as archive:
                _writestr_deflated(archive, "content.xml", f'<doc xmlns:text="{T}">{body}<text:p>incomplete')
            for event_cap in (3, 5, 9, 2_000_000):
                with mock.patch.object(office, "MAX_XML_EVENTS", event_cap):
                    with mock.patch.object(office, "_TEXT_BATCH_MIN_BYTES", 2**63):
                        expected = office.extract_opendocument(path)
                    with mock.patch.object(office, "_TEXT_BATCH_MIN_BYTES", 0), \
                         mock.patch.object(office, "_TEXT_BATCH_RUNS", 2):
                        self.assertEqual(office.extract_opendocument(path), expected)
            self.assertTrue(expected.startswith("first\ntwo & three\nnext\n中\ntail"))
            self.assertTrue(expected.endswith("beforenestedafter"))
            self.assertNotIn("incomplete", expected)


class XlsxBudgetTests(unittest.TestCase):
    def test_event_budget_truncates_millions_of_rows(self):
        # 20k rows are ~60k XML events; a budget of 1000 must stop the sheet.
        rows = "".join(
            f'<row r="{i}"><c><v>1</v></c><c><v>2</v></c></row>' for i in range(20_000)
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bomb.xlsx"
            with zipfile.ZipFile(path, "w") as archive:
                _writestr_deflated(
                    archive, "xl/worksheets/sheet1.xml",
                    f'<worksheet xmlns="{S}"><sheetData>{rows}</sheetData></worksheet>',
                )
            self.assertLess(path.stat().st_size, 120_000)
            with mock.patch.object(office, "MAX_XML_EVENTS", 1000):
                text = extract_text(path, "xlsx")
        lines = [line for line in text.splitlines() if line.strip()]
        self.assertTrue(0 < len(lines) < 500, f"the event budget bit: {len(lines)} lines")

    def test_shared_string_caps_drop_only_the_tail(self):
        rows = [["абв", "гд"], ["ежз", "ик"]]  # cyrillic: chars, not bytes
        shared = [cell for row in rows for cell in row]
        strings = "".join(f"<si><t>{cell}</t></si>" for cell in shared)
        sheet = "".join(
            f'<row r="{i}">'
            + "".join(f'<c t="s"><v>{shared.index(cell)}</v></c>' for cell in row)
            + "</row>"
            for i, row in enumerate(rows, start=1)
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "capped.xlsx"
            with zipfile.ZipFile(path, "w") as archive:
                _writestr_deflated(archive, "xl/sharedStrings.xml", f'<sst xmlns="{S}">{strings}</sst>')
                _writestr_deflated(
                    archive, "xl/worksheets/sheet1.xml",
                    f'<worksheet xmlns="{S}"><sheetData>{sheet}</sheetData></worksheet>',
                )
            # Two strings, 6 chars in total: the byte cap stops the third.
            with mock.patch.object(office, "MAX_SHARED_STRING_BYTES", 6):
                text = extract_text(path, "xlsx")
        self.assertIn("абв | гд", text)
        self.assertNotIn("ежз", text, "past the byte cap cells read empty")

    def test_shared_string_byte_cap_never_shifts_later_cell_references(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prefix.xlsx"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr(
                    "xl/sharedStrings.xml",
                    f'<sst xmlns="{S}"><si><t>first</t></si>'
                    '<si><t>too long for remaining budget</t></si>'
                    '<si><t>tiny</t></si></sst>',
                )
                archive.writestr(
                    "xl/worksheets/sheet1.xml",
                    f'<worksheet xmlns="{S}"><sheetData>'
                    '<row><c t="s"><v>0</v></c></row>'
                    '<row><c><v>42</v></c><c t="s"><v>1</v></c></row>'
                    '<row><c><v>43</v></c><c t="s"><v>2</v></c></row>'
                    '</sheetData></worksheet>',
                )
            self.assertEqual(office.extract_xlsx(path).splitlines(),
                             ["first", "42 | too long for remaining budget", "43 | tiny"])
            for detach in ("0", "1"):
                with self.subTest(detach=detach), \
                     mock.patch.dict("os.environ", {"AUTOFIND_DETACH_XLSX_XML": detach}), \
                     mock.patch.object(office, "_DETACH_XLSX_MIN_BYTES", 0), \
                     mock.patch.object(office, "MAX_SHARED_STRING_BYTES", 9):
                    self.assertEqual(office.extract_xlsx(path).splitlines(),
                                     ["first", "42 | ", "43 | tiny"])
                    with mock.patch.object(office, "MAX_SHARED_STRINGS", 1):
                        self.assertEqual(office.extract_xlsx(path).splitlines(),
                                         ["first", "42 | ", "43 | "])
                    with mock.patch.object(office, "MAX_SHARED_STRINGS", 2):
                        self.assertEqual(office.extract_xlsx(path).splitlines(),
                                         ["first", "42 | ", "43 | tiny"])

    def test_sparse_shared_strings_keep_count_cap_and_missing_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gapped.xlsx"
            strings = ("exceeds", "a", "exceeds again", "b", "c")
            indices = (-1, 0, 1, 2, 3, 4, 99)
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr(
                    "xl/sharedStrings.xml",
                    f'<sst xmlns="{S}">' +
                    "".join(f"<si><t>{text}</t></si>" for text in strings) + "</sst>",
                )
                archive.writestr(
                    "xl/worksheets/sheet1.xml",
                    f'<worksheet xmlns="{S}"><sheetData>' +
                    "".join(f'<row><c><v>{i}</v></c><c t="s"><v>{i}</v></c></row>'
                            for i in indices) + '</sheetData></worksheet>',
                )
            with mock.patch.object(office, "MAX_SHARED_STRING_BYTES", 3), \
                 mock.patch.object(office, "MAX_SHARED_STRINGS", 2):
                self.assertEqual(office.extract_xlsx(path).splitlines(),
                                 ["-1 | ", "0 | ", "1 | a", "2 | ", "3 | b", "4 | ", "99 | "])

    def test_shared_string_count_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "capped.xlsx"
            with zipfile.ZipFile(path, "w") as archive:
                _writestr_deflated(
                    archive, "xl/sharedStrings.xml",
                    '<sst xmlns="{}">{}</sst>'.format(
                        S, "".join(f"<si><t>s{i}</t></si>" for i in range(10))),
                )
                cells = "".join(
                    f'<row r="{i}"><c t="s"><v>{i}</v></c></row>' for i in range(10)
                )
                _writestr_deflated(
                    archive, "xl/worksheets/sheet1.xml",
                    f'<worksheet xmlns="{S}"><sheetData>{cells}</sheetData></worksheet>',
                )
            with mock.patch.object(office, "MAX_SHARED_STRINGS", 3):
                text = extract_text(path, "xlsx")
        self.assertIn("s0", text)
        self.assertIn("s2", text)
        self.assertNotIn("s5", text)


class EpubBudgetTests(unittest.TestCase):
    def test_window_truncates_a_giant_chapter(self):
        chapter = "".join(f"<p>sentence {i:05d} about nothing much</p>" for i in range(20_000))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bomb.epub"
            with zipfile.ZipFile(path, "w") as archive:
                _writestr_deflated(archive, "OEBPS/ch1.xhtml", f"<html><body>{chapter}</body></html>")
            with mock.patch.object(office, "MAX_XML_INPUT_BYTES", 2048):
                text = extract_text(path, "epub")
        self.assertTrue(text)
        self.assertIn("sentence 00000", text)
        self.assertNotIn("sentence 19999", text)

    def test_archive_budget_ends_the_book_after_some_chapters(self):
        chapter = "<p>" + "word " * 500 + "</p>"  # ~2.5 KB each, x12 chapters
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "book.epub"
            with zipfile.ZipFile(path, "w") as archive:
                for index in range(1, 13):
                    _writestr_deflated(
                        archive, f"OEBPS/ch{index}.xhtml", f"<html><body>{chapter}</body></html>"
                    )
            # 30 KB of budget across the whole archive: some chapters in.
            with mock.patch.object(office, "MAX_ARCHIVE_BYTES", 30_000):
                text = extract_text(path, "epub")
        chapters = len(text.splitlines())
        self.assertTrue(0 < chapters < 12, f"archive budget stopped the book at {chapters}")


class OdtBudgetTests(unittest.TestCase):
    def test_window_truncates_giant_content(self):
        body = "".join(f"<text:p>строка {i:05d} текста</text:p>" for i in range(30_000))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bomb.odt"
            with zipfile.ZipFile(path, "w") as archive:
                _writestr_deflated(
                    archive, "content.xml", f'<office xmlns:text="{T}">{body}</office>'
                )
            with mock.patch.object(office, "MAX_XML_INPUT_BYTES", 4096):
                text = extract_text(path, "odt")
        self.assertTrue(text)
        self.assertIn("строка 00000", text)
        self.assertNotIn("строка 29999", text)


class DocxBudgetTests(unittest.TestCase):
    @staticmethod
    def _document(paragraphs: int) -> str:
        body = "".join(
            f'<w:p><w:r><w:t>пункт {i:05d} документа</w:t></w:r></w:p>'
            for i in range(paragraphs)
        )
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'
        )

    def test_window_truncates_a_giant_document(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bomb.docx"
            with zipfile.ZipFile(path, "w") as archive:
                _writestr_deflated(archive, "word/document.xml", self._document(30_000))
            self.assertLess(path.stat().st_size, 120_000)
            with mock.patch.object(office, "MAX_XML_INPUT_BYTES", 4096):
                # The zip fallback directly: python-docx may be installed, and
                # the budgeted reader is what this test is about.
                text = docx_module._extract_via_zip(path)
        self.assertTrue(text)
        self.assertIn("пункт 00000", text)
        self.assertNotIn("пункт 29999", text)

    def test_event_budget_truncates_a_flood_of_paragraphs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "flood.docx"
            with zipfile.ZipFile(path, "w") as archive:
                _writestr_deflated(archive, "word/document.xml", self._document(5_000))
            with mock.patch.object(office, "MAX_XML_EVENTS", 60):
                text = docx_module._extract_via_zip(path)
        paragraphs = [line for line in text.splitlines() if line.strip()]
        self.assertTrue(0 < len(paragraphs) < 100, f"{len(paragraphs)} kept")

    def test_tables_and_paragraphs_still_read_in_body_order(self):
        document = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:document xmlns:w="{W}"><w:body>'
            '<w:p><w:r><w:t>before</w:t></w:r></w:p>'
            "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>left</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>right</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
            '<w:p><w:r><w:t>after</w:t></w:r></w:p>'
            "</w:body></w:document>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "table.docx"
            with zipfile.ZipFile(path, "w") as archive:
                _writestr_deflated(archive, "word/document.xml", document)
            text = docx_module._extract_via_zip(path)
        self.assertEqual(text.splitlines(), ["before", "left | right", "after"])

    def test_line_cap_stops_a_python_docx_flood(self):
        # A fake python-docx module: the budget on the collection loop is the
        # subject, not the library.
        class FakeParagraph:
            def __init__(self, text: str) -> None:
                self.text = text

        fake = mock.MagicMock()
        fake.Document.return_value.iter_inner_content.return_value = iter(
            FakeParagraph(f"line {i:06d}") for i in range(500)
        )
        fake_paragraph_module = mock.MagicMock()
        fake_paragraph_module.Paragraph = FakeParagraph
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "real.docx"
            path.write_bytes(b"stub")
            with mock.patch.dict("sys.modules", {
                "docx": fake, "docx.text.paragraph": fake_paragraph_module
            }), mock.patch.object(docx_module, "MAX_DOCX_LINES", 100):
                text = extract_text(path, "docx")
        self.assertEqual(len(text.splitlines()), 100)
        self.assertIn("line 000000", text)
        self.assertNotIn("line 000499", text)


class DoctypeRejectionTests(unittest.TestCase):
    """No office format in scope declares a DTD, so a DOCTYPE is hostile.

    The byte and event budgets cap what is *read*; entity expansion happens
    inside the parser, after the budget has already been paid. Refusing the
    declaration is the only way to keep a hostile entity out of the index, and
    it has to hold whichever extractor python-docx availability selects.
    """

    ENTITY = "AFENTITYPAYLOAD"

    @staticmethod
    def _docx_with_entity(path: Path) -> None:
        document = (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<!DOCTYPE w:document [<!ENTITY boom "{DoctypeRejectionTests.ENTITY}">]>'
            f'<w:document xmlns:w="{W}"><w:body>'
            f"<w:p><w:r><w:t>&boom;</w:t></w:r></w:p>"
            f"</w:body></w:document>"
        )
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("word/document.xml", document)

    def test_entity_payload_never_reaches_the_extracted_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "entity.docx"
            self._docx_with_entity(path)
            text = extract_text(path, "docx")
        self.assertNotIn(self.ENTITY, text, "entity expansion leaked into the index")

    def test_a_package_declaring_a_doctype_takes_the_bounded_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "entity.docx"
            self._docx_with_entity(path)
            self.assertTrue(docx_module._needs_bounded_path(path))

    def test_a_plain_package_keeps_the_fast_path(self):
        # The guard must not send every ordinary document down the slow reader.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plain.docx"
            document = (
                f'<?xml version="1.0" encoding="UTF-8"?>'
                f'<w:document xmlns:w="{W}"><w:body>'
                f"<w:p><w:r><w:t>ordinary</w:t></w:r></w:p>"
                f"</w:body></w:document>"
            )
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("word/document.xml", document)
            self.assertFalse(docx_module._needs_bounded_path(path))
            self.assertEqual(extract_text(path, "docx").strip(), "ordinary")


if __name__ == "__main__":
    unittest.main()
