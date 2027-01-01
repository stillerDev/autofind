"""FB2/MOBI/AZW3/OFD/WPS text extraction — AnyTXT format parity (plan 1.3).

FB2 and OFD are XML/ZIP containers; MOBI/AZW3 carry text in PalmDOC records
or an embedded XHTML. WPS spreadsheets are OOXML with a different extension.
All readers are best-effort: a malformed container returns "" and indexing
moves on, matching the other extractors' contract.
"""

from __future__ import annotations

import os
import re
import zipfile
from collections.abc import Iterator
from pathlib import Path

from .prefix import read_prefix as _read_prefix

_OFD_MAX_XML_FILES = 1000
_OFD_READ_CHUNK = 64 * 1024
_FB2_STREAM_MIN_BYTES = 1024 * 1024
_FB2_PARTS = re.compile(
    r"<(?:p|title|annotation|text-author)[^>]*>(.*?)</(?:p|title|annotation|text-author)>",
    re.DOTALL | re.IGNORECASE,
)
_FB2_MARKUP = re.compile(r"<[^>]+>")
_FB2_XML_ENCODING = re.compile(rb"\bencoding\s*=\s*(['\"])([A-Za-z][A-Za-z0-9._-]{0,40})\1")
# Common ASCII-compatible Cyrillic XML encodings. Do not interpret arbitrary
# codec names or body text as an encoding declaration.
_FB2_LEGACY_ENCODINGS = {
    b"windows-1251": "cp1251", b"cp1251": "cp1251",
    b"koi8-r": "koi8-r", b"koi8-u": "koi8-u",
    b"iso-8859-5": "iso8859-5", b"cp866": "cp866",
}
_XML_CHARACTER_REF = re.compile(r"&(?:amp|lt|gt|quot|apos|#[0-9]+|#x[0-9A-Fa-f]+);")
_XML_PREDEFINED = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}


def _xml_character_ref(match: re.Match[str]) -> str:
    raw = match.group(0)
    token = raw[1:-1]
    if token in _XML_PREDEFINED:
        return _XML_PREDEFINED[token]
    hexadecimal = token.startswith("#x")
    digits = token[2 if hexadecimal else 1:].lstrip("0") or "0"
    # Bound integer conversion and retain invalid references verbatim.
    if len(digits) > (6 if hexadecimal else 7):
        return raw
    code = int(digits, 16 if hexadecimal else 10)
    if code in (9, 10, 13) or 0x20 <= code <= 0xD7FF or 0xE000 <= code <= 0xFFFD or 0x10000 <= code <= 0x10FFFF:
        return chr(code)
    return raw


def _fb2_part_text(part: str) -> str:
    text = _FB2_MARKUP.sub("", part)
    # This is one-pass character decoding, not entity resolution or XML
    # parsing. Decode after removing tags so escaped literal "<...>" survives.
    return (_XML_CHARACTER_REF.sub(_xml_character_ref, text) if "&" in text else text).strip()


def _fb2_stream_parts(text: str, max_chars: int) -> str | None:
    """Same regex matches/cleanup, without retaining a Python list per pass."""
    matched = False
    groups: list[str] = []
    block: list[str] = []
    chars = 0
    for match in _FB2_PARTS.finditer(text):
        matched = True
        part = _fb2_part_text(match.group(1))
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


def _decode_fb2(data: bytes) -> str:
    # FictionBook documents may explicitly declare a legacy Cyrillic
    # encoding. Inspect only the bounded initial XML declaration.
    if data.startswith((b"<?xml ", b"<?xml\t", b"<?xml\r", b"<?xml\n")):
        end = data.find(b"?>", 5, 512)
        if end != -1:
            match = _FB2_XML_ENCODING.search(data, 5, end)
            if match:
                codec = _FB2_LEGACY_ENCODINGS.get(match.group(2).lower())
                if codec is not None:
                    return data.decode(codec, errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("utf-8", "replace")


def extract_fb2(path: str | Path, max_bytes: int = 20 * 1024 * 1024) -> str:
    """FictionBook 2: readable text from <p> elements plus metadata."""
    data = _read_prefix(path, max_bytes)
    text = _decode_fb2(data)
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
            cleaned = [_fb2_part_text(part) for part in parts]
            if cleaned:
                return "\n".join(part for part in cleaned if part)[:max_bytes]
    return _FB2_MARKUP.sub(" ", text)[:max_bytes]


_OFD_TEXT = re.compile(r"<(?:TextCode|Content)[^>]*>(.*?)</(?:TextCode|Content)>", re.DOTALL | re.IGNORECASE)
_OFD_TAG = re.compile(r"<[^>]+>")


def _ofd_parts(body: str) -> Iterator[str]:
    # Large pages may contain a very high node count. Yield bounded groups
    # without materializing either all matches or all cleaned node strings.
    pending: list[str] = []
    for match in _OFD_TEXT.finditer(body):
        chunk = match.group(1)
        cleaned = (_OFD_TAG.sub("", chunk) if "<" in chunk else chunk).strip()
        if cleaned:
            pending.append(cleaned)
        if len(pending) >= 512:
            yield " ".join(pending)
            pending.clear()
    if pending:
        yield " ".join(pending)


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
                del data
                out.extend(_ofd_parts(body))
                del body
    except (OSError, EOFError, RuntimeError, zipfile.BadZipFile):
        pass
    return " ".join(out)[:max_bytes]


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


# Neither HTML marker contains a letter with non-ASCII case variants.
# Search for the marker directly instead of allocating one or two lowercased
# copies of the entire decoded book.
_MOBI_MARKUP = re.compile(r"<(?:html|body)", re.IGNORECASE)


_MOBI_TEXT_BLOCK = 64 * 1024


def _collapse_book_whitespace(text: str) -> str:
    """Equivalent to regex whitespace collapse without a full-book word list."""
    if len(text) <= _MOBI_TEXT_BLOCK:
        return " ".join(text.split())
    joined: list[str] = []
    pending = False
    for pos in range(0, len(text), _MOBI_TEXT_BLOCK):
        piece = text[pos:pos + _MOBI_TEXT_BLOCK]
        clean = " ".join(piece.split())
        if clean:
            # A block boundary may be inside a word or inside a whitespace
            # run. Preserve only actual whitespace, including all-empty blocks.
            if joined and (pending or piece[0].isspace()):
                joined.append(" ")
            joined.append(clean)
        pending = piece[-1].isspace()
    return "".join(joined)


def extract_mobi(path: str | Path, max_bytes: int = 20 * 1024 * 1024) -> str:
    """MOBI/AZW3: uncompressed text or embedded HTML inside the container."""
    data = _read_prefix(path, max_bytes)
    for encoding in ("utf-8", "cp1252"):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if _MOBI_MARKUP.search(text):
            body = re.sub(r"<[^>]+>", " ", text)
            return _collapse_book_whitespace(body)[:max_bytes]
        if text.count(" ") / max(len(text), 1) > 0.05:
            return _collapse_book_whitespace(text)[:max_bytes]
    return ""
