"""Plain text and source code extraction."""

from __future__ import annotations

import re
from pathlib import Path

from ..config import MAX_FILE_BYTES

ENCODINGS = ("utf-8-sig", "utf-8", "cp1251", "koi8-r", "latin-1")
BINARY_MARKERS = (b"\x00", b"\xff\xd8\xff", b"PK\x03\x04", b"%PDF")
# C-level matching keeps the exact historical definition: only C0 controls,
# except LF/CR/TAB. Unicode controls outside that range remain unchanged.
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def extract_plain(path: str | Path, max_bytes: int = MAX_FILE_BYTES) -> str:
    """Read a text file, guessing the encoding. Returns '' for binaries."""
    with open(path, "rb") as handle:
        data = handle.read(max_bytes)
    return extract_plain_bytes(data)


def extract_plain_bytes(data: bytes) -> str:
    """Decode already-read bytes, guessing the encoding. Returns '' for binaries.

    Lets the indexer hash and extract from ONE read of the file instead of
    paying two open/read round-trips per file."""
    if not data:
        return ""
    # UTF-16 has NUL bytes in ASCII text; handle the BOM before the binary test.
    if data.startswith(b"\xff\xfe"):
        return data.decode("utf-16-le", errors="replace")
    if data.startswith(b"\xfe\xff"):
        return data.decode("utf-16-be", errors="replace")
    # JPEG/PDF/OPC (and a leading NUL) are binaries even when every byte decodes
    # cleanly as latin-1 — the marker table existed for exactly this case.
    if data.startswith(BINARY_MARKERS):
        return ""
    if b"\x00" in data[:4096]:
        return ""
    for encoding in ENCODINGS:
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if _looks_like_text(text):
            return text
    return data.decode("utf-8", errors="replace")


def _looks_like_text(text: str) -> bool:
    sample = text[:4096]
    if not sample:
        return True
    control = len(_CONTROL_CHARS.findall(sample))
    return control / len(sample) < 0.02
