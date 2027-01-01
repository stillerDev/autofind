"""PST cleanup fast paths must preserve the old Unicode/control semantics."""
from __future__ import annotations

import random
import re
import struct
from unittest.mock import patch

from core.extract import pst


def _legacy(text: str) -> str:
    text = "".join(ch if ch.isprintable() or ch in "\n\r\t" else " " for ch in text)
    return re.sub(r"\s+", " ", text).strip()


def test_all_ascii_characters_and_control_boundaries():
    alphabet = "".join(chr(n) for n in range(128))
    for value in ("", alphabet, alphabet[::-1], "a" + alphabet + "z", "Caf\u00e9 " + alphabet):
        assert pst._clean(value) == _legacy(value)
    for character in alphabet:
        text = f"left{character}right"
        assert pst._clean(text) == _legacy(text)


def test_unicode_whitespace_printability_and_random_mixed_text():
    rng = random.Random(44)
    alphabet = "ascii text\n\t\r\0\x7f\xa0\u200b\u2028\u2029\u3000\u4e2d\u0410\u0300\U0001f600\ud800"
    for _ in range(1500):
        text = "".join(rng.choices(alphabet, k=rng.randrange(200)))
        assert pst._clean(text) == _legacy(text)
    # Exercise every Unicode code point, including noncharacters/surrogates.
    for start in range(0, 0x110000, 65536):
        text = "".join(chr(n) for n in range(start, min(start + 65536, 0x110000)))
        assert pst._clean(text) == _legacy(text)


def test_tagged_and_real_marker_records_match_legacy(tmp_path):
    lines = ["Invoice sample 123", "Second line\r\nwith\twhitespace", "\u041f\u0440\u0438\u0432\u0435\u0442 \u4e2d\u6587", "bad\0control\x01text"]
    tagged = bytearray(pst.MAGIC)
    real = bytearray(pst.REAL_MAGIC + b"\0" * 32)
    for index, line in enumerate(lines):
        encoded = line.encode("utf-16le")
        tagged.extend(pst.TAGS[index] + struct.pack("<H", len(encoded)) + encoded)
        real.extend(pst.TAGS[index] + b"\0" * 4 + encoded.ljust(400, b" ") + b"\0" * 32)
    for source in (tagged, real, tagged[:-4], real[:-4]):
        path = tmp_path / "sample.pst"
        path.write_bytes(source)
        with patch.object(pst, "_clean", _legacy):
            expected = pst.extract_pst(path)
        assert pst.extract_pst(path) == expected


def test_pst_prefix_matches_original_cap_and_malformed_tail(tmp_path):
    body = "Invoice sample and report ".encode("utf-16le")
    frame = b"BODY" + struct.pack("<H", len(body)) + body
    path = tmp_path / "sample.pst"
    for value in (pst.MAGIC + frame * 3000, pst.REAL_MAGIC + b"SUBJ" + b"\0" * 4 + body + b"\0" * 100000):
        path.write_bytes(value)
        for cap in (0, 100, 65536, 65537, 100000, 20 * 1024 * 1024, -1):
            def legacy(path, max_bytes):
                with open(path, "rb") as handle:
                    return handle.read(max_bytes)
            with patch.object(pst, "_read_prefix", legacy):
                expected = pst.extract_pst(path, cap)
            assert pst.extract_pst(path, cap) == expected
