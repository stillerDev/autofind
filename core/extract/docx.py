"""DOCX extraction.

python-docx is optional: the fallback reads word/document.xml straight out of
the package, which covers paragraphs and tables in body order and needs no
third-party dependency.

Both paths are budgeted. python-docx parses the whole package into memory and
collects every paragraph, so a decompression bomb spends the process; the
zip fallback reads through the same capped window and event budget as the
other office formats (see office.py for the rationale). Past a cap the text
simply stops: a truncated document is still searchable.
"""

from __future__ import annotations

import gc
import os
import zipfile
from contextlib import suppress
from pathlib import Path
from xml.etree import ElementTree as ET

from .office import Budget, BudgetExhausted, declares_doctype, xml_events

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

# Paragraph and table lines kept from one document. Kensaku bounds this by its
# XML event budget; here the line count is the direct knob (python-docx has no
# event stream to charge).
MAX_DOCX_LINES = 100_000

# A package past either threshold goes straight to the bounded zip reader.
# python-docx materialises the whole OPC tree (and every paragraph) before our
# line cap applies, so a compressed bomb would spend the process first.
MAX_DOCX_XML_BYTES = 8 * 1024 * 1024
MAX_DOCX_ENTRIES = 500
_STREAM_DOCX_TABLE_MIN_BYTES = 4 * 1024 * 1024


def _needs_bounded_path(path: str | Path) -> bool:
    """Cheap zip-directory check: is this package too big for python-docx?

    A package that declares a DTD also comes here: python-docx parses through
    lxml, which expands internal entities, so the bounded reader (which
    refuses the declaration outright) is the only safe path for one.
    """
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_DOCX_ENTRIES:
                return True
            for info in infos:
                if info.filename == "word/document.xml":
                    if info.file_size > MAX_DOCX_XML_BYTES:
                        return True
                    return declares_doctype(archive, info.filename)
    except (zipfile.BadZipFile, OSError):
        # Not a readable OPC package: python-docx gets its chance and falls
        # through to the zip reader itself when it cannot open the file.
        return False
    return False


def _row_texts(row) -> list[str]:
    """Preserve every grid cell, including repeated horizontal spans."""
    texts: list[str] = []
    previous = None
    text = ""
    for cell in row.cells:
        # python-docx represents a horizontal merge by repeating the same
        # _Cell object for each occupied grid position. Its text is identical;
        # keep the repetitions in output but read/assemble it only once.
        if cell is not previous:
            text = cell.text.strip()
            previous = cell
        texts.append(text)
    return texts


def extract_docx(path: str | Path) -> str:
    if _needs_bounded_path(path):
        return _extract_via_zip(path)
    try:
        import docx  # type: ignore
        from docx.text.paragraph import Paragraph  # type: ignore
    except ImportError:
        return _extract_via_zip(path)

    try:
        document = docx.Document(str(path))
    except Exception:
        # python-docx insists on a full OPC package; a minimal or damaged file
        # that still has word/document.xml is readable by the fallback.
        return _extract_via_zip(path)

    try:
        # Match the bounded XML reader on old libraries without body iteration.
        if not hasattr(document, "iter_inner_content"):
            return _extract_via_zip(path)
        return _document_text(document, Paragraph)
    finally:
        # python-docx's package/part relationships form reference cycles.
        # Drop document and all helper-local row/paragraph wrappers before
        # requesting a young-generation collection in the explicit RAM mode.
        del document
        if os.environ.get("AUTOFIND_DOCX_GC") == "1" and gc.isenabled():
            with suppress(Exception):
                gc.collect(0)


def _document_text(document, paragraph_type) -> str:
    parts: list[str] = []
    for block in document.iter_inner_content():
        if len(parts) >= MAX_DOCX_LINES:
            break
        if isinstance(block, paragraph_type):
            text = block.text.strip()
            if text:
                parts.append(text)
        else:
            for row in block.rows:
                if len(parts) >= MAX_DOCX_LINES:
                    break
                cells = _row_texts(row)
                if any(cells):
                    parts.append(" | ".join(cells))
    return "\n".join(parts)


def _extract_via_zip(path: str | Path) -> str:
    try:
        with zipfile.ZipFile(path) as archive:
            if "word/document.xml" not in archive.namelist():
                return ""
            budget = Budget()
            lines: list[str] = []
            # Depth of open tables. A paragraph inside a table belongs to the
            # table's ` | `-joined row, not to the body; a nested table is
            # covered when its outer table ends.
            tbl_depth = 0
            bounded_rows = (
                os.environ.get("AUTOFIND_STREAM_DOCX_TABLES", "0") == "1"
                and archive.getinfo("word/document.xml").file_size >= _STREAM_DOCX_TABLE_MIN_BYTES
            )
            stack: list[ET.Element] = []
            pending_table: list[str] = []
            try:
                for event, node in xml_events(
                    archive, "word/document.xml", budget, events=("start", "end")
                ):
                    if bounded_rows and event == "start" and (tbl_depth or node.tag == f"{W}tbl"):
                        stack.append(node)  # Only track ancestry within tables.
                    if node.tag == f"{W}tbl":
                        if event == "start":
                            tbl_depth += 1
                        else:
                            tbl_depth -= 1
                            if tbl_depth == 0:
                                if bounded_rows:
                                    # The old parser publishes a table only
                                    # once it closes. Keep that transaction
                                    # boundary if a byte/event budget fires.
                                    lines.extend(pending_table)
                                    pending_table.clear()
                                else:
                                    _table(node, lines)
                                node.clear()
                    elif (bounded_rows and node.tag == f"{W}tr" and event == "end"
                          and tbl_depth == 1 and len(stack) >= 2
                          and stack[-2].tag == f"{W}tbl"):
                        # Only direct rows of the outer table are read by
                        # _table(). Nested tables/wrappers remain untouched.
                        line = _row_line(node)
                        if line is not None:
                            pending_table.append(line)
                        node.clear()
                        stack[-2].remove(node)
                    elif node.tag == f"{W}p" and event == "end" and tbl_depth == 0:
                        text = "".join(
                            node.text or "" for node in node.iter(f"{W}t")
                        ).strip()
                        if text:
                            lines.append(text)
                        node.clear()  # body paragraphs are the bulk: drop as we go
                    if bounded_rows and event == "end" and stack:
                        stack.pop()
            except (ET.ParseError, BudgetExhausted, zipfile.BadZipFile, KeyError, OSError):
                # A truncated stream ends in a ParseError with the read text
                # already collected; a fired budget raises explicitly.
                pass
            return "\n".join(lines)
    except (zipfile.BadZipFile, OSError, KeyError):
        return ""


def _row_line(row: ET.Element) -> str | None:
    cells = []
    for cell in row.findall(f"{W}tc"):
        cell_text = " ".join(
            "".join(node.text or "" for node in paragraph.iter(f"{W}t"))
            for paragraph in cell.findall(f"{W}p")
        ).strip()
        cells.append(cell_text)
    return " | ".join(cells) if any(cells) else None


def _table(table: ET.Element, lines: list[str]) -> None:
    for row in table.findall(f"{W}tr"):
        line = _row_line(row)
        if line is not None:
            lines.append(line)
