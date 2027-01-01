"""Minimal PDF fallback literal bytes keep the historical escape semantics."""
from __future__ import annotations

import random
import re
import sys
import zlib
from unittest.mock import patch

from core.extract import pdf


def _legacy(raw):
    result = bytearray()
    index = 0
    while index < len(raw):
        char = raw[index:index + 1]
        if char != b"\\":
            result += char
            index += 1
            continue
        nxt = raw[index + 1:index + 2]
        if nxt in pdf.ESCAPES:
            result += pdf.ESCAPES[nxt]
            index += 2
        elif nxt.isdigit():
            octal = re.match(rb"[0-7]{1,3}", raw[index + 1:index + 4])
            result.append(int(octal.group(0), 8) & 0xFF if octal else 32)
            index += 1 + (len(octal.group(0)) if octal else 1)
        else:
            index += 2
    return result.decode("utf-8", errors="replace")


def test_literal_random_bytes_and_escape_boundaries():
    values = [b"", b"ordinary text", b"\xff\x00", b"\\", b"\\8", b"\\99",
              b"\\07", b"\\777", b"\\7777", b"\\141\\142\\143", b"\\(text\\)",
              b"prefix" * 1000 + b"\\054" + b"tail" * 1000, bytes(range(256)) * 4]
    values.extend(b"\\" + bytes([value]) for value in range(256))
    rng = random.Random(71)
    alphabet = b"abc0123456789\\\x00\xff\t\n()"
    values.extend(bytes(rng.choices(alphabet, k=rng.randrange(200))) for _ in range(5000))
    for value in values:
        assert pdf._decode_literal(value) == _legacy(value)


def test_minimal_pdf_dispatch_keeps_text_with_optional_readers_absent(tmp_path):
    path = tmp_path / "sample.pdf"
    raw = b"BT (ordinary text) Tj 0 -12 Td (escaped\\040text\\(part\\)) Tj ET"
    stream = zlib.compress(raw)
    path.write_bytes(b"%PDF-1.4\nstream\n" + stream + b"\nendstream\n")
    with patch.dict(sys.modules, {"pymupdf": None, "pypdf": None}):
        with patch.object(pdf, "_decode_literal", _legacy):
            expected = pdf.extract_pdf(path, ocr=False)
        assert pdf.extract_pdf(path, ocr=False) == expected
        assert "ordinary text" in expected and "escaped text(part)" in expected
