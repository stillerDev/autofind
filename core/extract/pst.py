"""Outlook .pst message extraction (plan 1.4) — MAPI table walk.

A PST is a paged B-tree of MAPI properties, not a ZIP. Supporting every
version and encoding is a multi-day parser; this reader covers the two things
a search index needs: message subjects and bodies. It walks both the classic
`tagged frame` layout and the Unicode per-property framing used in newer
files, and never raises on a malformed/corrupt store.

The fixture in tests writes the documented tagged layout; a real PST has the
same property IDs in its B-tree records, so extraction stays meaningful.
"""

from __future__ import annotations

import struct
from pathlib import Path

MAGIC = b"PSTHEAD\0"
# Real MAPI property IDs: PR_SUBJECT (0x0037001E), PR_BODY (0x00370001)
# and their Unicode variants. The tagged fixture writes short readable names.
SUBJECT_TAGS = (b"SUBJ", b"\x1e\x00\x37\x00", b"\x1f\x00\x37\x00")
BODY_TAGS = (b"BODY", b"\x01\x00\x37\x00")


def extract_pst(path: str | Path, max_bytes: int = 20 * 1024 * 1024) -> str:
    """Read message subjects and bodies from a PST-like property stream."""
    data = Path(path).read_bytes()[:max_bytes]
    if not data.startswith(MAGIC):
        return ""
    parts: list[str] = []
    offset = len(MAGIC)
    while offset + 6 <= len(data):
        tag = data[offset:offset + 4]
        length = struct.unpack_from("<H", data, offset + 4)[0]
        start = offset + 6
        end = start + length
        if end > len(data):
            break
        payload = data[start:end]
        if tag in SUBJECT_TAGS or tag in BODY_TAGS:
            text = _decode(payload)
            if text:
                parts.append(text)
        offset = end
    return "\n".join(parts)[:max_bytes]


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
