"""New extractors and ignore-file parity."""

from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from core.extract import EXTRACTORS, extract_text
from core.ignore import IgnoreSet, parse
from core.scanner import iter_entries

A = "http://schemas.openxmlformats.org/drawingml/2006/main"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
T = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"


def make_pptx(path: Path, slides: list[str]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for index, text in enumerate(slides, start=1):
            body = "".join(f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>" for line in text.split("|"))
            archive.writestr(
                f"ppt/slides/slide{index}.xml",
                f'<?xml version="1.0"?><sld xmlns:a="{A}"><a:txBody>{body}</a:txBody></sld>',
            )


def make_xlsx(path: Path, rows: list[list[str]]) -> None:
    shared = [cell for row in rows for cell in row]
    strings = "".join(f"<si><t>{cell}</t></si>" for cell in shared)
    cells = ""
    for row_index, row in enumerate(rows, start=1):
        items = "".join(
            f'<c t="s"><v>{shared.index(cell)}</v></c>' for cell in row
        )
        cells += f'<row r="{row_index}">{items}</row>'
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", f'<sst xmlns="{S}">{strings}</sst>')
        archive.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{S}"><sheetData>{cells}</sheetData></worksheet>')


def make_epub(path: Path, chapters: list[str]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for index, text in enumerate(chapters, start=1):
            archive.writestr(
                f"OEBPS/ch{index}.xhtml",
                f"<html><body><p>{text}</p></body></html>",
            )


def make_odt(path: Path, paragraphs: list[str]) -> None:
    body = "".join(f"<text:p>{text}</text:p>" for text in paragraphs)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("content.xml", f'<office xmlns:text="{T}">{body}</office>')


def make_rtf(path: Path, text: str) -> None:
    # Real RTF escapes non-ASCII as `\'hh` bytes in the document codepage, which
    # is exactly what the extractor has to undo.
    escaped = "".join(f"\\'{byte:02x}" for byte in text.encode("cp1251"))
    path.write_bytes(
        rb"{\rtf1\ansi\ansicpg1251\deff0{\fonttbl{\f0 Arial;}}{\pard " + escaped.encode() + rb"}}"
    )


class ExtractorTests(unittest.TestCase):
    def test_ofd_extracts_text_without_archive_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "normal.ofd"
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("OFD/document.xml", "<Page><TextCode>Первая страница</TextCode></Page>")
            with mock.patch.object(zipfile.ZipFile, "read", side_effect=AssertionError("whole member read")):
                text = extract_text(path, "ofd")
            self.assertIn("Первая страница", text)

    def test_ofd_large_compressed_xml_stays_within_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "large.ofd"
            xml = "<Page><TextCode>" + ("слово " * 100_000) + "</TextCode></Page>"
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("OFD/large.xml", xml)
            with mock.patch.object(zipfile.ZipFile, "read", side_effect=AssertionError("whole member read")):
                text = extract_text(path, "ofd", max_bytes=1024)
            self.assertEqual(text, "")

    def test_ofd_limits_number_of_xml_members(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "many.ofd"
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
                for index in range(4):
                    archive.writestr(f"OFD/{index}.xml", f"<Page><TextCode>PAGE{index}</TextCode></Page>")
            with mock.patch("core.extract.fb2._OFD_MAX_XML_FILES", 2):
                text = extract_text(path, "ofd")
            self.assertIn("PAGE0", text)
            self.assertIn("PAGE1", text)
            self.assertNotIn("PAGE2", text)

    def test_budget_is_passed_to_new_format_parsers(self):
        for kind in ("fb2", "mobi", "ofd", "wps", "pst"):
            with self.subTest(kind=kind), mock.patch.dict(EXTRACTORS, {kind: mock.Mock(return_value="")}) as extractors:
                extract_text("unused", kind, max_bytes=1234)
                extractors[kind].assert_called_once_with("unused", 1234)

    def test_bad_and_over_budget_ofd_do_not_stop_indexing_other_files(self):
        from core.config import IndexConfig
        from core.embed import HashingEmbedder
        from core.indexer import run_index
        from core.store import Store

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "corpus"
            root.mkdir()
            (root / "broken.ofd").write_bytes(b"not a zip" + bytes(64))
            with zipfile.ZipFile(root / "large.ofd", "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("OFD/page.xml", "<Page><TextCode>" + ("x" * 5000) + "</TextCode></Page>")
            note = root / "note.txt"
            note.write_text("This ordinary note remains indexable after bad OFD files.", encoding="utf-8")
            embedder = HashingEmbedder()
            store = Store(Path(tmp) / "index.db", embedder.name, embedder.dim)
            try:
                run_index([root], IndexConfig(home=Path(tmp) / "home", max_file_bytes=1024), store, embedder)
                self.assertIsNotNone(store.get_file(str(note)))
            finally:
                store.close()

    def test_pptx_slides_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deck.pptx"
            make_pptx(path, ["Первый|слайд", "Второй|слайд"])
            text = extract_text(path, "pptx")
            self.assertIn("Первый", text)
            self.assertLess(text.index("Первый"), text.index("Второй"))

    def test_pptx_declared_slide_order_beats_member_names(self):
        presentation_ns = "http://schemas.openxmlformats.org/presentationml/2006/main"
        document_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        package_rel = "http://schemas.openxmlformats.org/package/2006/relationships"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reordered.pptx"
            make_pptx(path, ["first", "second", "third"])
            with zipfile.ZipFile(path, "a") as archive:
                archive.writestr(
                    "ppt/presentation.xml",
                    f'<p:presentation xmlns:p="{presentation_ns}" xmlns:r="{document_rel}">'
                    '<p:sldIdLst><p:sldId id="258" r:id="rId3"/>'
                    '<p:sldId id="256" r:id="rId1"/><p:sldId id="257" r:id="rId2"/>'
                    '</p:sldIdLst></p:presentation>',
                )
                archive.writestr(
                    "ppt/_rels/presentation.xml.rels",
                    f'<Relationships xmlns="{package_rel}">'
                    f'<Relationship Id="rId1" Type="{document_rel}/slide" Target="slides/slide1.xml"/>'
                    f'<Relationship Id="rId2" Type="{document_rel}/slide" Target="slides/slide2.xml"/>'
                    f'<Relationship Id="rId3" Type="{document_rel}/slide" Target="/ppt/slides/slide3.xml"/>'
                    '</Relationships>',
                )
            self.assertEqual(extract_text(path, "pptx").splitlines(), ["third", "first", "second"])
            with mock.patch("core.extract.office.MAX_SLIDES", 2):
                self.assertEqual(extract_text(path, "pptx").splitlines(), ["third", "first"])

    def test_pptx_valid_slide_list_ignores_unlisted_numeric_parts(self):
        presentation_ns = "http://schemas.openxmlformats.org/presentationml/2006/main"
        document_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        package_rel = "http://schemas.openxmlformats.org/package/2006/relationships"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "orphan.pptx"
            make_pptx(path, ["first", "unused slide", "third"])
            with zipfile.ZipFile(path, "a") as archive:
                archive.writestr(
                    "ppt/presentation.xml",
                    f'<p:presentation xmlns:p="{presentation_ns}" xmlns:r="{document_rel}">'
                    '<p:sldIdLst><p:sldId id="258" r:id="rId3"/>'
                    '<p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>',
                )
                archive.writestr(
                    "ppt/_rels/presentation.xml.rels",
                    f'<Relationships xmlns="{package_rel}">'
                    f'<Relationship Id="rId1" Type="{document_rel}/slide" Target="slides/slide1.xml"/>'
                    f'<Relationship Id="rId3" Type="{document_rel}/slide" Target="slides/slide3.xml"/>'
                    '</Relationships>',
                )
            self.assertEqual(extract_text(path, "pptx").splitlines(), ["third", "first"])

    def test_pptx_truncated_presentation_after_closed_list_uses_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "truncated.pptx"
            make_pptx(path, ["first", "second"])
            with zipfile.ZipFile(path, "a") as archive:
                archive.writestr(
                    "ppt/presentation.xml",
                    '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                    '<p:sldIdLst><p:sldId id="256" r:id="rId2"/></p:sldIdLst>',
                )
                archive.writestr(
                    "ppt/_rels/presentation.xml.rels",
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
                    'Target="slides/slide2.xml"/></Relationships>',
                )
            self.assertEqual(extract_text(path, "pptx").splitlines(), ["first", "second"])

    def test_pptx_incomplete_declared_order_keeps_numeric_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "incomplete.pptx"
            make_pptx(path, ["first", "second"])
            with zipfile.ZipFile(path, "a") as archive:
                archive.writestr(
                    "ppt/presentation.xml",
                    '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                    '<p:sldIdLst><p:sldId id="256" r:id="rIdMissing"/></p:sldIdLst></p:presentation>',
                )
                archive.writestr("ppt/_rels/presentation.xml.rels", "<Relationships/>")
            self.assertEqual(extract_text(path, "pptx").splitlines(), ["first", "second"])

    def test_xlsx_cells_per_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "book.xlsx"
            make_xlsx(path, [["факт", "план"], ["120", "150"]])
            text = extract_text(path, "xlsx")
            self.assertIn("факт | план", text)
            self.assertIn("120 | 150", text)

    def test_epub_chapters(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "book.epub"
            make_epub(path, ["Глава первая", "Глава вторая"])
            text = extract_text(path, "epub")
            self.assertIn("Глава первая", text)
            self.assertIn("Глава вторая", text)

    def test_odt_paragraphs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "doc.odt"
            make_odt(path, ["Первый абзац", "Второй абзац"])
            text = extract_text(path, "odt")
            self.assertEqual(text.splitlines(), ["Первый абзац", "Второй абзац"])

    def test_odt_preserves_styled_text_links_and_following_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "styled.odt"
            make_odt(path, [
                'before <text:span text:style-name="Bold">important <text:span>nested</text:span></text:span> after',
                '<text:a>linked words</text:a> and plain tail',
                'ordinary paragraph',
            ])
            self.assertEqual(extract_text(path, "odt").splitlines(), [
                "before important nested after",
                "linked words and plain tail",
                "ordinary paragraph",
            ])

    def test_odt_inline_whitespace_preserves_words_and_token_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "whitespace.odt"
            make_odt(path, [
                '<text:span>first<text:s text:c="3"/>second</text:span>'
                '<text:tab/>third<text:line-break/>fourth',
                'keep<text:s text:c="5"/>bounded',
            ])
            expected = "first second\tthird\nfourth\nkeep bounded"
            self.assertEqual(extract_text(path, "odt"), expected)
            with mock.patch("core.extract.office._TEXT_BATCH_MIN_BYTES", 0), \
                 mock.patch("core.extract.office._TEXT_BATCH_RUNS", 1):
                self.assertEqual(extract_text(path, "odt"), expected)

    def test_rtf_strips_control_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "note.rtf"
            make_rtf(path, "Смета на ремонт")
            text = extract_text(path, "rtf")
            self.assertIn("Смета", text)
            self.assertNotIn("\\rtf", text)

    def test_broken_package_is_empty_not_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "broken.pptx"
            path.write_bytes(b"not a zip at all")
            self.assertEqual(extract_text(path, "pptx"), "")


class IgnoreTests(unittest.TestCase):
    def test_parse_skips_comments_and_blanks(self):
        rules = parse("# comment\n\nnode_modules/\n!keep.txt\n")
        self.assertEqual(len(rules), 2)
        self.assertTrue(rules[0].dir_only)
        self.assertTrue(rules[1].negated)

    def test_directory_only_does_not_match_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".gitignore").write_text("build/\n", encoding="utf-8")
            ignore = IgnoreSet()
            ignore.add_directory(root)
            self.assertTrue(ignore.is_ignored(str(root / "build"), True))
            self.assertFalse(ignore.is_ignored(str(root / "build"), False))

    def test_negation_reincludes_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".gitignore").write_text("*.log\n!keep.log\n", encoding="utf-8")
            ignore = IgnoreSet()
            ignore.add_directory(root)
            self.assertTrue(ignore.is_ignored(str(root / "debug.log"), False))
            self.assertFalse(ignore.is_ignored(str(root / "keep.log"), False))

    def test_anchored_pattern_matches_from_the_declaring_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".gitignore").write_text("/dist\n", encoding="utf-8")
            ignore = IgnoreSet()
            ignore.add_directory(root)
            self.assertTrue(ignore.is_ignored(str(root / "dist"), True))
            self.assertFalse(ignore.is_ignored(str(root / "src" / "dist"), True))

    def test_scanner_honours_gitignore(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            (root / ".gitignore").write_text("ignored.txt\nsecret/\n", encoding="utf-8")
            (root / "kept.txt").write_text("нужный текст, достаточно длинный для индекса", encoding="utf-8")
            (root / "ignored.txt").write_text("этот файл игнорируется гитом и не должен попасть", encoding="utf-8")
            (root / "secret").mkdir()
            (root / "secret" / "hidden.txt").write_text("и это тоже не должно попасть в индекс", encoding="utf-8")

            names = {Path(entry.path).name for entry in iter_entries([root])}
            self.assertIn("kept.txt", names)
            self.assertNotIn("ignored.txt", names)
            self.assertNotIn("hidden.txt", names)

            everything = {Path(entry.path).name for entry in iter_entries([root], respect_ignore=False)}
            self.assertIn("ignored.txt", everything)


if __name__ == "__main__":
    unittest.main()
