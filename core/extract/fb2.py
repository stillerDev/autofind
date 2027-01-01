"""FB2/MOBI/AZW3/OFD/WPS text extraction — AnyTXT format parity (plan 1.3).

FB2 and OFD are XML/ZIP containers; MOBI/AZW3 carry text in PalmDOC records
or an embedded XHTML. WPS spreadsheets are OOXML with a different extension.
All readers are best-effort: a malformed container returns "" and indexing
moves on, matching the other extractors' contract.
"""

from __future__ import annotations

import os
import re
import sys
import zipfile
from pathlib import Path

_OFD_MAX_XML_FILES = 1000
_OFD_READ_CHUNK = 64 * 1024
_FB2_STREAM_MIN_BYTES = 1024 * 1024
_FB2_PARTS = re.compile(
    r"<(?:p|title|annotation|text-author)[^>]*>(.*?)</(?:p|title|annotation|text-author)>",
    re.DOTALL | re.IGNORECASE,
)
_FB2_MARKUP = re.compile(r"<[^>]+>")


def _fb2_stream_parts(text: str, max_chars: int) -> str | None:
    """Same regex matches/cleanup, without retaining a Python list per pass."""
    matched = False
    groups: list[str] = []
    block: list[str] = []
    chars = 0
    for match in _FB2_PARTS.finditer(text):
        matched = True
        part = _FB2_MARKUP.sub("", match.group(1)).strip()
        if not part:
            continue
        if chars >= max_chars:
            break
        if chars:
            chars += 1  # newline separating two nonempty paragraphs
        take = min(len(part), max_chars - chars)
        block.append(part[:take])  # an empty tail preserves a capped newline
        chars += take
        if len(block) >= 512:
            groups.append("\n".join(block))
            block.clear()
        if chars >= max_chars:
            break
    if block:
        groups.append("\n".join(block))
    # Distinguish no regex matches (legacy markup fallback) from one or more
    # matches whose cleaned text is empty (legacy empty result).
    return "\n".join(groups) if matched else None


def _read_prefix(path: str | Path, max_bytes: int) -> bytes:
    """Avoid allocating the entire 20 MiB cap for short e-books."""
    with open(path, "rb") as handle:
        # Keep unusual/custom read-size semantics (including negative caps).
        if type(max_bytes) is not int or not 64 * 1024 < max_bytes <= sys.maxsize:
            return handle.read(max_bytes)
        # The opened file's size is an allocation hint, not an EOF proof.
        # Probe one byte beyond it and continue to the cap if the file grew.
        try:
            hint = os.fstat(handle.fileno()).st_size + 1
        except OSError:
            hint = 64 * 1024
        first = min(max_bytes, max(64 * 1024, hint))
        data = handle.read(first)
        if len(data) == first and first < max_bytes:
            data += handle.read(max_bytes - first)
        return data


def extract_fb2(path: str | Path, max_bytes: int = 20 * 1024 * 1024) -> str:
    """FictionBook 2: readable text from <p> elements plus metadata."""
    data = _read_prefix(path, max_bytes)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("utf-8", "replace")
    stream = (os.environ.get("AUTOFIND_STREAM_FB2_PARTS", "0") == "1"
              and max_bytes >= 0 and len(data) >= _FB2_STREAM_MIN_BYTES)
    if stream:
        del data  # The decoded text is sufficient from this point on.
    if text.lstrip().startswith("<"):
        if stream:
            result = _fb2_stream_parts(text, max_bytes)
            if result is not None:
                return result
        else:
            parts = _FB2_PARTS.findall(text)
            cleaned = [_FB2_MARKUP.sub("", part).strip() for part in parts]
            if cleaned:
                return "\n".join(part for part in cleaned if part)[:max_bytes]
    return _FB2_MARKUP.sub(" ", text)[:max_bytes]


def extract_oofd(path: str | Path, max_bytes: int = 20 * 1024 * 1024) -> str:
    """OFD (Chinese open document format): a ZIP of XML pages."""
    out: list[str] = []
    try:
        with zipfile.ZipFile(path) as archive:
            total_read = 0
            xml_count = 0
            for info in archive.infolist():
                if not info.filename.lower().endswith(".xml"):
                    continue
                if xml_count >= _OFD_MAX_XML_FILES or total_read >= max_bytes:
                    break
                xml_count += 1
                # ZipInfo's declared size lets us reject over-budget members
                # before inflating them. Still count actual bytes below: the
                # archive metadata is not trusted.
                if info.file_size > max_bytes or info.file_size > max_bytes - total_read:
                    break
                data = bytearray()
                with archive.open(info, "r") as member:
                    while True:
                        remaining = min(max_bytes - total_read, max_bytes - len(data))
                        if remaining <= 0:
                            break
                        block = member.read(min(_OFD_READ_CHUNK, remaining))
                        if not block:
                            break
                        data.extend(block)
                        total_read += len(block)
                # Do not parse a truncated XML member. Text from earlier pages
                # remains useful if a later page is corrupt or over budget.
                if len(data) != info.file_size:
                    break
                body = data.decode("utf-8", "replace")
                # OFD text sits in <Text><TextCode>..</TextCode></Text> nodes.
                chunks = re.findall(r"<(?:TextCode|Content)[^>]*>(.*?)</(?:TextCode|Content)>",
                                    body, re.DOTALL | re.IGNORECASE)
                out.extend(re.sub(r"<[^>]+>", "", chunk).strip() for chunk in chunks)
    except (OSError, EOFError, RuntimeError, zipfile.BadZipFile):
        pass
    return " ".join(chunk for chunk in out if chunk)[:max_bytes]


def extract_wps(path: str | Path, max_bytes: int = 20 * 1024 * 1024) -> str:
    """WPS spreadsheet (OOXML like xlsx, different extension)."""
    try:
        import openpyxl
    except ImportError:
        return ""
    try:
        if Path(path).stat().st_size > max_bytes:
            return ""
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except (OSError, ValueError, KeyError):
        return ""
    parts: list[str] = []
    for sheet in book.worksheets:
        for row in sheet.iter_rows(values_only=True):
            parts.append(" ".join(str(value) for value in row if value is not None))
            if sum(len(part) for part in parts) > max_bytes:
                break
    book.close()
    return "\n".join(parts)[:max_bytes]


def extract_mobi(path: str | Path, max_bytes: int = 20 * 1024 * 1024) -> str:
    """MOBI/AZW3: uncompressed text or embedded HTML inside the container."""
    data = _read_prefix(path, max_bytes)
    for encoding in ("utf-8", "cp1252"):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "<html" in text.lower() or "<body" in text.lower():
            body = re.sub(r"<[^>]+>", " ", text)
            return re.sub(r"\s+", " ", body).strip()[:max_bytes]
        if text.count(" ") / max(len(text), 1) > 0.05:
            return re.sub(r"\s+", " ", text).strip()[:max_bytes]
    return ""
