"""FB2/MOBI/AZW3/OFD/WPS text extraction — AnyTXT format parity (plan 1.3).

FB2 and OFD are XML/ZIP containers; MOBI/AZW3 carry text in PalmDOC records
or an embedded XHTML. WPS spreadsheets are OOXML with a different extension.
All readers are best-effort: a malformed container returns "" and indexing
moves on, matching the other extractors' contract.
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path


def extract_fb2(path: str | Path, max_bytes: int = 20 * 1024 * 1024) -> str:
    """FictionBook 2: readable text from <p> elements plus metadata."""
    data = Path(path).read_bytes()[:max_bytes]
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("utf-8", "replace")
    if text.lstrip().startswith("<"):
        parts = re.findall(r"<(?:p|title|annotation|text-author)[^>]*>(.*?)</(?:p|title|annotation|text-author)>",
                           text, re.DOTALL | re.IGNORECASE)
        cleaned = [re.sub(r"<[^>]+>", "", part).strip() for part in parts]
        if cleaned:
            return "\n".join(part for part in cleaned if part)[:max_bytes]
    return re.sub(r"<[^>]+>", " ", text)[:max_bytes]


def extract_oofd(path: str | Path, max_bytes: int = 20 * 1024 * 1024) -> str:
    """OFD (Chinese open document format): a ZIP of XML pages."""
    out: list[str] = []
    try:
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if not name.lower().endswith(".xml"):
                    continue
                body = archive.read(name)[:max_bytes].decode("utf-8", "replace")
                # OFD text sits in <Text><TextCode>..</TextCode></Text> nodes.
                chunks = re.findall(r"<(?:TextCode|Content)[^>]*>(.*?)</(?:TextCode|Content)>",
                                    body, re.DOTALL | re.IGNORECASE)
                out.extend(re.sub(r"<[^>]+>", "", chunk).strip() for chunk in chunks)
    except (OSError, zipfile.BadZipFile):
        return ""
    return " ".join(chunk for chunk in out if chunk)[:max_bytes]


def extract_wps(path: str | Path, max_bytes: int = 20 * 1024 * 1024) -> str:
    """WPS spreadsheet (OOXML like xlsx, different extension)."""
    try:
        import openpyxl
    except ImportError:
        return ""
    try:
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
    data = Path(path).read_bytes()[:max_bytes]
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
