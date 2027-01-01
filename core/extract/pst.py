"""Outlook .pst message extraction — best-effort, with honest limits.

A PST is a paged B-tree of MAPI properties, not a ZIP and not a flat text
stream. A complete [MS-PST] implementation (NDB layers, block and link tables,
compressibility, Unicode/ANSI variants) is a full parser of its own; this
reader does the useful part for a search index without claiming to be a mail
client:

* real files begin with ``!BDN`` (the documented magic) — accept them and
  scan their bytes for MAPI property-id markers plus UTF-16/UTF-8 payloads;
* the legacy synthetic ``PSTHEAD\\0`` fixture layout stays supported so old
  exports and the regression test keep working;
* malformed input returns an empty string instead of raising.

Strings recovered from a real PST are heuristic: a subject or body may be
missed when its record crosses a block boundary. The README states this.
"""

from __future__ import annotations

import re
import struct
from pathlib import Path

from .prefix import read_prefix as _read_prefix

MAGIC = b"PSTHEAD\0"       # legacy synthetic export layout
REAL_MAGIC = b"!BDN"       # [MS-PST] header magic
# Real MAPI property IDs: PR_SUBJECT (0x0037001E/1F), PR_BODY (0x00370001/2)
# and their Unicode variants. The tagged fixture writes short readable names.
SUBJECT_TAGS = (b"SUBJ", b"\x1e\x00\x37\x00", b"\x1f\x00\x37\x00")
BODY_TAGS = (b"BODY", b"\x01\x00\x37\x00", b"\x02\x00\x37\x00")
TAGS = SUBJECT_TAGS + BODY_TAGS
_MIN_TEXT = 4
_ASCII_NONPRINTABLE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _decode(payload: bytes) -> str:
    """UTF-16LE first (real PSTs), UTF-8 fallback for simple exports."""
    if len(payload) % 2 == 0:
        try:
            text = payload.decode("utf-16le")
            if text and text.count("\x00") <= len(text) // 10:
                return text.strip("\x00").strip()
        except UnicodeDecodeError:
            pass
    try:
        return payload.decode("utf-8", "replace").strip("\x00").strip()
    except UnicodeDecodeError:
        return ""


def _clean(text: str) -> str:
    if not text.isprintable():
        if text.isascii():
            # Exact ASCII equivalent of isprintable() except allowed CR/LF/TAB.
            text = _ASCII_NONPRINTABLE.sub(" ", text)
        else:
            text = "".join(ch if ch.isprintable() or ch in "\n\r\t" else " " for ch in text)
    return " ".join(text.split())


def _tagged_records(data: bytes, offset: int) -> list[str]:
    """The legacy fixture layout: [tag:4s][length:H][payload]."""
    parts: list[str] = []
    while offset + 6 <= len(data):
        tag = data[offset:offset + 4]
        length = struct.unpack_from("<H", data, offset + 4)[0]
        start = offset + 6
        end = start + length
        if end > len(data):
            break
        if tag in TAGS:
            text = _clean(_decode(data[start:end]))
            if len(text) >= _MIN_TEXT:
                parts.append(text)
        offset = end
    return parts


def _scan_real(data: bytes) -> list[str]:
    """Scan a real PST for MAPI markers followed by UTF-16/UTF-8 text.

    Property markers in an NDB body are followed by a type word, size dword
    and payload. Offsets vary by PST version, so instead of trusting one
    documented shape we try a few windows after each marker and keep only
    strings that look like prose. This can miss records; it cannot fabricate
    text from arbitrary binary data.
    """
    parts: list[str] = []
    seen: set[str] = set()
    for tag in TAGS:
        start = 0
        while True:
            at = data.find(tag, start)
            if at < 0:
                break
            start = at + 1
            for skip in (4, 6, 8, 10, 12, 16):
                begin = at + len(tag) + skip
                if begin + 8 > len(data):
                    continue
                payload = data[begin:begin + 400]
                text = _clean(_decode(payload))
                if "\ufffd" in text:
                    text = text.split("\ufffd", 1)[0].strip()
                if len(text) >= _MIN_TEXT and text not in seen:
                    seen.add(text)
                    parts.append(text)
                break
    return parts


def extract_pst(path: str | Path, max_bytes: int = 20 * 1024 * 1024) -> str:
    """Read message subjects and bodies from a PST or PST-like stream."""
    data = _read_prefix(path, max_bytes)
    if data.startswith(MAGIC):
        parts = _tagged_records(data, len(MAGIC))
    elif data.startswith(REAL_MAGIC):
        parts = _scan_real(data)
    else:
        return ""
    return "\n".join(parts)[:max_bytes]
