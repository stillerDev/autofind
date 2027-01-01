"""Office and e-book extraction with nothing but the standard library.

Every format here is a zip of XML (OOXML, OpenDocument, EPUB) or a plain markup
stream (RTF), so `zipfile` + `ElementTree` covers them. That keeps the installer
small, which is the whole point of the project's bundle budget.

Zip bombs: these formats are compressed containers, and a few hundred kilobytes
can legally expand to gigabytes — a hostile file must never wedge an indexing
run. Every archive member is therefore read through a byte-capped window, and
XML parsing is charged to per-archive event and shared-string budgets (the same
numbers Kensaku 1.0.17 fixed on after its own fuzzing round). When a budget
fires, the extractor returns the text read so far: for search, a truncated
document beats not indexing the file at all, so the truncation is handled here
and never surfaces as an error.
"""

from __future__ import annotations

import codecs
import os
import re
import zipfile
from array import array
from bisect import bisect_left
from collections.abc import Callable
from pathlib import Path
from xml.etree import ElementTree as ET

from .fb2 import _xml_character_ref

A_T = "{http://schemas.openxmlformats.org/drawingml/2006/main}t"
P_SLIDE_ID = "{http://schemas.openxmlformats.org/presentationml/2006/main}sldId"
P_SLIDE_LIST = "{http://schemas.openxmlformats.org/presentationml/2006/main}sldIdLst"
_DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
R_ID = "{" + _DOC_REL + "}id"
PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"
S_SI = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}si"
S_T = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t"
S_V = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}v"
S_ROW = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}row"
S_C = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}c"
TEXT_P = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}p"
TEXT_H = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}h"
TEXT_SPAN = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}span"
TEXT_A = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}a"
_ODF_INLINE_WHITESPACE = {
    "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}s": " ",
    "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}tab": "\t",
    "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}line-break": "\n",
}

MAX_SHEET_ROWS = 20_000
MAX_SLIDES = 500
MAX_EPUB_PARTS = 400

# ---------------------------------------------------------- zip-bomb budgets

# Decompressed bytes read from ONE archive member. A small zip can expand to
# gigabytes; the event and string budgets bound the work we keep, but a single
# giant text node would still be buffered whole by the parser. Truncating the
# window turns a decompression bomb into a normal truncated document.
MAX_XML_INPUT_BYTES = 64 * 1024 * 1024

# Decompressed bytes charged to ONE archive across all of its members. The
# per-member window alone lets 400 EPUB chapters each claim their full 64 MB.
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024

# XML end-events processed for one archive. The output limits alone do not
# stop a crafted file: it can hold millions of empty elements that never add a
# byte to the text but still cost parser time. This is the budget that bounds
# the work.
MAX_XML_EVENTS = 2_000_000

# Shared strings kept while reading an XLSX: at most MAX_SHARED_STRINGS
# retained strings and MAX_SHARED_STRING_BYTES of their text. Cells referring
# to a string outside the retained set read empty.
MAX_SHARED_STRINGS = 20_000
MAX_SHARED_STRING_BYTES = 8 * 1024 * 1024
_DETACH_XLSX_MIN_BYTES = 4 * 1024 * 1024
_TEXT_BATCH_MIN_BYTES = 4 * 1024 * 1024
_TEXT_BATCH_RUNS = 512
_XLSX_ROW_BATCH_ROWS = 4096
_XLSX_ROW_BATCH_CHARS = 512 * 1024


class BudgetExhausted(Exception):
    """A budget fired. Extractors catch this and keep what they have."""


class Budget:
    """Per-archive accounting, shared by every member of one container."""

    __slots__ = ("bytes", "events")

    def __init__(self) -> None:
        self.bytes = 0
        self.events = 0


class _BoundedReader:
    """File-like view of one decompressed member that stops at `limit` bytes
    and charges every byte to the archive budget.

    It stops rather than raising on the window limit, so the parser sees a
    truncated stream and fails with an ordinary ParseError we catch — the bomb
    never materialises in memory. The archive-wide budget raises
    `BudgetExhausted`, which the caller keeps partial text through.
    """

    def __init__(self, stream, budget: Budget, limit: int) -> None:
        self._stream = stream
        self._budget = budget
        self._limit = limit
        self._read = 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = self._limit - self._read
        size = min(size, self._limit - self._read)
        if size <= 0:
            return b""
        data = self._stream.read(size)
        self._read += len(data)
        self._budget.bytes += len(data)
        if self._budget.bytes > MAX_ARCHIVE_BYTES:
            raise BudgetExhausted("archive decompression budget exhausted")
        return data

    def close(self) -> None:
        self._stream.close()


def bounded_read(archive: zipfile.ZipFile, name: str, budget: Budget) -> bytes:
    """One member's bytes under the window and archive budgets. Markup readers
    (EPUB chapters) use this instead of `archive.read`, which decompresses
    without a limit."""
    with archive.open(name) as raw:
        # MAX_XML_INPUT_BYTES is read here, not captured at import, so tests
        # can shrink the window.
        return _BoundedReader(raw, budget, MAX_XML_INPUT_BYTES).read(MAX_XML_INPUT_BYTES)


_DOCTYPE = b"<!doctype"
_ENTITY = b"<!entity"
# Longest marker is 9 bytes; keeping that many bytes of overlap catches one
# split across two reads.
_MARKER_CARRY = 9


class _NoDoctype:
    """Refuse a DTD before the parser sees it.

    OOXML, ODF and EPUB never declare one, and ElementTree cannot be told to
    leave entities unexpanded. The byte and event budgets cap what is read,
    but expansion happens inside the parser after the budget is paid, so a
    single `<!ENTITY boom "....">` would smuggle arbitrary text into the
    index for the cost of a few bytes on disk.
    """

    __slots__ = ("_carry", "_stream")

    def __init__(self, stream) -> None:
        self._stream = stream
        self._carry = b""

    def read(self, size: int = -1) -> bytes:
        data = self._stream.read(size)
        if data:
            window = (self._carry + data).lower()
            if _DOCTYPE in window or _ENTITY in window:
                raise ET.ParseError("DOCTYPE is not allowed")
            self._carry = window[-_MARKER_CARRY:]
        return data

    def close(self) -> None:
        self._stream.close()


def declares_doctype(archive: zipfile.ZipFile, name: str) -> bool:
    """Does one member open with a DTD? Cheap enough to run per document.

    `_needs_bounded_path` uses this to keep a hostile package away from
    python-docx, which parses with lxml and would expand the entity.
    """
    try:
        with archive.open(name) as raw:
            head = raw.read(4096).lower()
    except (KeyError, OSError, zipfile.BadZipFile):
        return False
    return _DOCTYPE in head or _ENTITY in head


def xml_events(archive: zipfile.ZipFile, name: str, budget: Budget, events=("end",),
               detach_cleared: str | None = None):
    """(event, element) pairs from one member, under the input window and the
    per-archive event budget. The generator raises `BudgetExhausted` past the
    event cap; a truncated stream ends in `ET.ParseError`, which callers catch
    the same way."""
    with archive.open(name) as raw:
        reader = _NoDoctype(_BoundedReader(raw, budget, MAX_XML_INPUT_BYTES))
        detach = (detach_cleared is not None and events == ("end",)
                  and os.environ.get("AUTOFIND_DETACH_XLSX_XML", "0") == "1"
                  and archive.getinfo(name).file_size >= _DETACH_XLSX_MIN_BYTES)
        if not detach:
            for event, elem in ET.iterparse(reader, events=events):
                budget.events += 1
                if budget.events > MAX_XML_EVENTS:
                    raise BudgetExhausted("xml event budget exhausted")
                yield event, elem
            return
        stack: list[ET.Element] = []
        for event, elem in ET.iterparse(reader, events=("start", "end")):
            if event == "start":
                stack.append(elem)
                continue  # Preserve the original end-event budget.
            budget.events += 1
            if budget.events > MAX_XML_EVENTS:
                raise BudgetExhausted("xml event budget exhausted")
            yield event, elem
            stack.pop()
            # Callers already consumed and cleared these XLSX nodes. Leaving
            # their empty shells attached to a large shared-string table still
            # costs a Python object per entry. Never detach unconsumed values
            # or descendants needed when a complete row/string is decoded.
            if (stack and elem.tag == detach_cleared and not len(elem)
                    and not elem.attrib and elem.text is None and elem.tail is None):
                stack[-1].remove(elem)


# Keep the exception tuple in one place: a dead member must cost a slide or a
# chapter, never the whole file. ValueError rides along because a malformed
# shared-string index (`<v>not-a-number</v>`) raises it from `int()` mid-parse.
_DEATHS = (ET.ParseError, BudgetExhausted, zipfile.BadZipFile, KeyError, OSError, ValueError)


def _pptx_slide_order(archive: zipfile.ZipFile, budget: Budget, names: list[str],
                      numeric_order: list[str]) -> list[str]:
    """Resolve the declared first slides; retain numeric fallback for old,
    incomplete or unsupported packages."""
    fallback = numeric_order[:MAX_SLIDES]
    presentation = "ppt/presentation.xml"
    relationships = "ppt/_rels/presentation.xml.rels"
    if not fallback or presentation not in names or relationships not in names:
        return fallback
    wanted: list[str] = []
    list_complete = False
    try:
        for _, node in xml_events(archive, presentation, budget):
            if node.tag == P_SLIDE_ID and len(wanted) < MAX_SLIDES:
                reference = node.get(R_ID)
                if reference is None:
                    return fallback
                wanted.append(reference)
            elif node.tag == P_SLIDE_LIST:
                if list_complete:
                    return fallback
                list_complete = True
            node.clear()
        # A complete parsed presentation list is authoritative, even if
        # fewer slides are listed than there are numeric ZIP members.
        # Missing or truncated metadata retains the legacy fallback.
        if not list_complete or len(set(wanted)) != len(wanted):
            return fallback
        if not wanted:
            return []
        pending = set(wanted)
        valid_members = set(numeric_order)
        mapped: dict[str, str] = {}
        for _, node in xml_events(archive, relationships, budget):
            if (node.tag == PKG_REL and node.get("Type") == _DOC_REL + "/slide"
                    and node.get("TargetMode") != "External"):
                reference = node.get("Id")
                target = node.get("Target", "")
                if reference is not None and reference in pending:
                    member = target[1:] if target.startswith("/") else "ppt/" + target
                    # Reorder only the canonical slide members already
                    # recognized by the extractor, never other targets.
                    if member not in valid_members:
                        return fallback
                    mapped[reference] = member
                    pending.remove(reference)
                    if not pending:
                        break
            node.clear()
        if pending or len(set(mapped.values())) != len(wanted):
            return fallback
        return [mapped[reference] for reference in wanted]
    except _DEATHS:
        return fallback


def extract_pptx(path: str | Path) -> str:
    """Slide text in slide order. Speaker notes are skipped on purpose: they are
    rarely what you are searching for and double the noise."""
    parts: list[str] = []
    budget = Budget()
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        slides = [
            (int(match.group(1)), name)
            for name in names
            if (match := re.fullmatch(r"ppt/slides/slide(\d+)\.xml", name)) is not None
        ]
        numeric_order = [name for _, name in sorted(slides, key=lambda item: item[0])]
        for name in _pptx_slide_order(archive, budget, names, numeric_order):
            texts: list[str] = []
            batches: list[str] = []
            try:
                # Generated slides can have hundreds of thousands of small
                # text runs. Join bounded groups instead of retaining a Python
                # string per run until the end of the slide.
                batch_runs = archive.getinfo(name).file_size >= _TEXT_BATCH_MIN_BYTES
                for _, node in xml_events(archive, name, budget):
                    if node.tag == A_T and node.text and node.text.strip():
                        texts.append(node.text)
                        if batch_runs and len(texts) >= _TEXT_BATCH_RUNS:
                            batches.append(" ".join(texts))
                            texts.clear()
                    node.clear()  # leaf nodes: clearing keeps the tree flat
            except _DEATHS:
                pass  # one dead or truncated slide keeps the text read so far
            if batches:
                if texts:
                    batches.append(" ".join(texts))
                parts.append(" ".join(batches))
            elif texts:
                parts.append(" ".join(texts))
    return "\n".join(parts)


def _append_xlsx_rows(encoded: bytearray, lines: list[str]) -> None:
    """Retain exact row newlines without promoting a wide batch to UCS-4."""
    if encoded:
        encoded.extend(b"\n")
    if len(lines) == 1 and len(lines[0]) > _XLSX_ROW_BATCH_CHARS:
        # A late oversized cell must not allocate an equally large UTF-8
        # temporary. Slicing by code points also preserves supplementary text.
        text = lines[0]
        for start in range(0, len(text), _XLSX_ROW_BATCH_CHARS):
            encoded.extend(text[start:start + _XLSX_ROW_BATCH_CHARS].encode("utf-8", "surrogatepass"))
    else:
        encoded.extend("\n".join(lines).encode("utf-8", "surrogatepass"))
    lines.clear()


def extract_xlsx(path: str | Path) -> str:
    """Cell values sheet by sheet, one line per row, ` | ` between cells."""
    lines: list[str] = []
    encoded: bytearray | None = None
    can_batch = True
    line_chars = 0
    budget = Budget()
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        shared: list[str] = []
        shared_ids: array | None = None
        if "xl/sharedStrings.xml" in names:
            # The table cells we keep are capped, so capping the string table
            # to match is safe: past the caps the cells read empty anyway.
            kept_bytes = 0
            source_index = -1
            try:
                for _, item in xml_events(archive, "xl/sharedStrings.xml", budget, detach_cleared=S_SI):
                    if item.tag != S_SI:
                        continue
                    source_index += 1
                    # Keep parsing and charging every XML event after the
                    # count cap, but no later item can enter the retained
                    # string table. Avoid assembling text we will discard.
                    if len(shared) < MAX_SHARED_STRINGS:
                        text = "".join(node.text or "" for node in item.iter(S_T))
                        if kept_bytes + len(text) <= MAX_SHARED_STRING_BYTES:
                            # Ordinary tables remain a dense list. Only a
                            # retained entry after a skipped one requires
                            # recording the original (bounded) XML ordinals.
                            if shared_ids is None and source_index != len(shared):
                                shared_ids = array("I", range(len(shared)))
                            if shared_ids is not None:
                                shared_ids.append(source_index)
                            shared.append(text)
                            kept_bytes += len(text)
                    item.clear()
            except _DEATHS:
                pass  # rows below read whatever strings made it through

        sheets = [
            (int(match.group(1)), name)
            for name in names
            if (match := re.fullmatch(r"xl/worksheets/sheet(\d+)\.xml", name)) is not None
        ]
        for _, name in sorted(sheets, key=lambda item: item[0]):
            # The row cap is per sheet: one 20k-row sheet must not silence every
            # sheet that follows it in the workbook.
            rows_on_sheet = 0
            try:
                for _, row in xml_events(archive, name, budget, detach_cleared=S_ROW):
                    if row.tag != S_ROW:
                        continue
                    if rows_on_sheet >= MAX_SHEET_ROWS:
                        break
                    cells: list[str] = []
                    for cell in row.iter(S_C):
                        kind = cell.get("t")
                        value = cell.find(S_V)
                        if kind == "s" and value is not None and value.text:
                            index = int(value.text)
                            if shared_ids is None:
                                cells.append(shared[index] if 0 <= index < len(shared) else "")
                            else:
                                position = bisect_left(shared_ids, index)
                                cells.append(
                                    shared[position]
                                    if position < len(shared_ids) and shared_ids[position] == index else ""
                                )
                        elif kind == "inlineStr":
                            cells.append("".join(node.text or "" for node in cell.iter(S_T)))
                        elif value is not None and value.text:
                            cells.append(value.text)
                    if any(cell.strip() for cell in cells):
                        line = " | ".join(cells)
                        if (encoded is not None and lines
                                and line_chars + len(line) > _XLSX_ROW_BATCH_CHARS):
                            _append_xlsx_rows(encoded, lines)
                            line_chars = 0
                        lines.append(line)
                        if can_batch:
                            line_chars += len(line)
                            if encoded is None and len(lines) >= _XLSX_ROW_BATCH_ROWS:
                                # Only dense, reasonably short rows benefit.
                                # An initial wide-cell table stays on the
                                # established path rather than making a giant
                                # extra normalization buffer.
                                if line_chars > _XLSX_ROW_BATCH_CHARS:
                                    can_batch = False
                                else:
                                    first = "\n".join(lines).encode("utf-8", "surrogatepass")
                                    # Dense BMP/CJK text can be narrower in
                                    # Python Unicode than UTF-8. Leave that
                                    # initial shape on the established path.
                                    if len(first) > 2 * line_chars + len(lines):
                                        can_batch = False
                                    else:
                                        encoded = bytearray(first)
                                        lines.clear()
                                        line_chars = 0
                                    del first
                            elif encoded is not None and (len(lines) >= _XLSX_ROW_BATCH_ROWS
                                                          or line_chars >= _XLSX_ROW_BATCH_CHARS):
                                _append_xlsx_rows(encoded, lines)
                                line_chars = 0
                        del line
                        rows_on_sheet += 1
                    row.clear()  # rows are the bulk of a sheet: drop as we go
            except _DEATHS:
                continue  # truncated sheet: keep the rows read so far
    if encoded is not None:
        if lines:
            _append_xlsx_rows(encoded, lines)
        return encoded.decode("utf-8", "surrogatepass")
    return "\n".join(lines)


_EPUB_CHARACTER_REF = re.compile(r"&(?:nbsp|amp|lt|gt|quot|apos|#[0-9]+|#x[0-9A-Fa-f]+);")


def _epub_character_ref(match: re.Match[str]) -> str:
    if match.group() == "&nbsp;":
        return " "
    # FictionBook and XHTML share XML predefined/numeric character references.
    # Convert in one pass so escaped literal reference text stays literal.
    value = _xml_character_ref(match)
    return " " if value == "\u00a0" else value


def _strip_markup(blob: bytes) -> str:
    text = blob.decode("utf-8", errors="replace")
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    if "&" in text:
        text = _EPUB_CHARACTER_REF.sub(_epub_character_ref, text)
    # Normal single spaces already equal the replacement. Skip the regex
    # entirely when it cannot change the text; otherwise keep its exact path.
    if "  " not in text and "\t" not in text:
        return text
    return re.sub(r"[ \t]+", " ", text)


def extract_epub(path: str | Path) -> str:
    """Chapter text in spine order when the OPF is readable, else file order."""
    parts: list[str] = []
    budget = Budget()
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        order: list[str] = []
        opf = next((name for name in names if name.lower().endswith(".opf")), None)
        if opf:
            # One streaming pass collects manifest items and spine refs; the
            # spine is rebuilt from them after the element budget ends the
            # parse, so a giant OPF costs one bounded pass.
            manifest: dict[str, str] = {}
            idrefs: list[str] = []
            try:
                for _, node in xml_events(archive, opf, budget):
                    tag = node.tag.rsplit("}", 1)[-1]
                    if tag == "item" and node.get("id") and node.get("href"):
                        manifest[node.get("id")] = node.get("href")
                    elif tag == "itemref" and node.get("idref"):
                        idrefs.append(node.get("idref"))
                    node.clear()
            except _DEATHS:
                pass
            base = opf.rsplit("/", 1)[0] + "/" if "/" in opf else ""
            order = [base + manifest[ref] for ref in idrefs if ref in manifest]
        if not order:
            order = [name for name in names
                     if name.lower().endswith((".xhtml", ".html", ".htm"))]
        for name in order[:MAX_EPUB_PARTS]:
            # ZipFile.open resolves the member through its existing name
            # dictionary. Missing spine targets are already caught below;
            # avoid a linear scan of every archive name per chapter.
            try:
                # The window caps one chapter; a bomb chapter becomes a
                # truncated one instead of a decompression stall.
                # Trim each chapter before retaining it. Otherwise final
                # joining keeps the untrimmed and stripped book in memory.
                part = _strip_markup(bounded_read(archive, name, budget)).strip()
                if part:
                    parts.append(part)
            except BudgetExhausted:
                break  # the archive budget is spent: no further chapter fits
            except _DEATHS:
                # One broken chapter is not the end of the book: the comment
                # above promises to keep reading the ones after it.
                continue
    return "\n".join(parts)


def extract_opendocument(path: str | Path) -> str:
    """ODT/ODS/ODP: `content.xml` paragraphs and headings."""
    lines: list[str] = []
    batches: list[str] = []
    budget = Budget()
    with zipfile.ZipFile(path) as archive:
        if "content.xml" not in archive.namelist():
            return ""
        try:
            batch_lines = archive.getinfo("content.xml").file_size >= _TEXT_BATCH_MIN_BYTES
            for _, node in xml_events(archive, "content.xml", budget):
                if node.tag in (TEXT_P, TEXT_H):
                    text = "".join(node.itertext()).strip()
                    if text:
                        lines.append(text)
                        if batch_lines and len(lines) >= _TEXT_BATCH_RUNS:
                            batches.append("\n".join(lines))
                            lines.clear()
                elif node.tag in (TEXT_SPAN, TEXT_A):
                    # These inline runs belong to the enclosing paragraph or
                    # heading, including their following plain-text tail.
                    # Clearing them now would erase both before itertext().
                    continue
                elif node.tag in _ODF_INLINE_WHITESPACE:
                    # Preserve a search-text separator and the following
                    # visible text. Repeated-space counts describe layout,
                    # so one space is sufficient for searchable word breaks.
                    node.text = _ODF_INLINE_WHITESPACE[node.tag]
                    continue
                node.clear()  # paragraphs and headings are what we keep
        except _DEATHS:
            pass  # truncated content: the paragraphs read so far stand
    if batches:
        if lines:
            batches.append("\n".join(lines))
        return "\n".join(batches)
    return "\n".join(lines)


_RTF_SKIP = re.compile(r"\{\\\*.*?\}", re.S)
_RTF_CONTROL = re.compile(r"\\[a-zA-Z]+-?\d* ?")
_RTF_HEX = re.compile(r"\\'([0-9a-fA-F]{2})")
# No following pattern to backtrack into: possessive repetition avoids
# retaining a regex stack entry per byte on a long one-line escape run.
_RTF_HEX_RUN = re.compile(r"(?:\\'[0-9a-fA-F]{2})++")
_RTF_MULTIBYTE_CODEPAGES = frozenset({932, 936, 949, 950, 1361, 65001})


_RTF_SUB_MIN_CHARS = 2 * 1024 * 1024
_RTF_SUB_TILE = 512 * 1024
_RTF_SPACE = re.compile(r"[ \t]+")


def _rtf_sub(pattern: re.Pattern[str], replacement: str | Callable[[re.Match[str]], str], text: str) -> str:
    """Use C regex substitutions in independent newline-bounded slices.

    Control words, hex escapes and horizontal whitespace cannot cross LF.
    Partitioning only at LF preserves the exact matches and replacement
    ordering, while avoiding a document-sized list of regex result pieces.
    The destination pattern *can* cross LF and always uses the legacy path.
    A long single-line document also keeps its original whole-stream path.
    """
    if (len(text) < _RTF_SUB_MIN_CHARS
            or pattern not in (_RTF_HEX, _RTF_HEX_RUN, _RTF_CONTROL, _RTF_SPACE)):
        return pattern.sub(replacement, text)
    chunks: list[str] = []
    start = 0
    while start < len(text):
        boundary = text.find("\n", start + _RTF_SUB_TILE)
        end = len(text) if boundary < 0 else boundary + 1
        chunks.append(pattern.sub(replacement, text[start:end]))
        start = end
    return "".join(chunks)


# These stdlib single-byte codepages decode each byte independently. Other
# codepages keep the existing callback, including custom registered codecs.
_RTF_SINGLE_BYTE_CACHE = frozenset({437, 850, 852, 855, 857, 858, 866, 874, *range(1250, 1259)})


def _rtf_hex_decoder(codepage: int, codec: str) -> Callable[[re.Match[str]], str]:
    if codepage not in _RTF_SINGLE_BYTE_CACHE:
        return lambda match: bytes([int(match.group(1), 16)]).decode(codec, errors="replace")
    # One document owns this table. At most 22**2 spellings of two ASCII hex
    # digits exist (including both cases); decode every spelling at most once.
    decoded: dict[str, str] = {}

    def decode(match: re.Match[str]) -> str:
        key = match.group(1)
        value = decoded.get(key)
        if value is None:
            value = bytes([int(key, 16)]).decode(codec, errors="replace")
            decoded[key] = value
        return value

    return decode


def extract_rtf(path: str | Path) -> str:
    """RTF is plain markup: drop destinations, control words and braces.

    RTF is a disk file, not a compressed container, so there is no expansion
    gap to close; the scanner's size caps already bound the read.
    """
    raw = Path(path).read_bytes().decode("latin-1", errors="replace")
    # RTF declares the codepage of \'xx escapes with \ansicpgNNNN. cp1251 stays
    # the default for files that omit it; an unknown code is ignored rather
    # than turning the whole document into an exception.
    codepage = 1251
    declared = re.search(r"\\ansicpg(\d+)", raw)
    if declared:
        candidate = f"cp{declared.group(1)}"
        try:
            codecs.lookup(candidate)
            codepage = int(declared.group(1))
        except LookupError:
            pass
    codec = f"cp{codepage}"
    raw = _rtf_sub(_RTF_SKIP, " ", raw)
    if codepage in _RTF_MULTIBYTE_CODEPAGES:
        def decode_run(match: re.Match[str]) -> str:
            # Adjacent escaped bytes may form one character in the declared
            # codepage. Decode them together, not as isolated bytes.
            data = bytes.fromhex(match.group().replace("\\'", ""))
            try:
                return data.decode(codec)
            except UnicodeDecodeError:
                # A malformed sequence keeps the historical byte-by-byte
                # replacement rather than losing the rest of the document.
                return "".join(bytes([byte]).decode(codec, errors="replace") for byte in data)

        raw = _rtf_sub(_RTF_HEX_RUN, decode_run, raw)
    else:
        raw = _rtf_sub(
            _RTF_HEX, _rtf_hex_decoder(codepage, codec), raw
        )
    raw = _rtf_sub(_RTF_CONTROL, " ", raw)
    raw = raw.replace("\\{", "{").replace("\\}", "}").replace("\\\\", "\\")
    raw = raw.replace("{", " ").replace("}", " ")
    return _rtf_sub(_RTF_SPACE, " ", raw).strip()
