from __future__ import annotations

import random
import re
from pathlib import Path

import pytest

from core.extract import office


@pytest.mark.parametrize("tile", [1, 7, 31, 128])
def test_rtf_substitution_slices_are_exact(tile, monkeypatch):
    monkeypatch.setattr(office, "_RTF_SUB_MIN_CHARS", 1)
    monkeypatch.setattr(office, "_RTF_SUB_TILE", tile)
    rng = random.Random(2027)
    fragments = [r"\pard\plain\f0 ", r"\ansicpg1251", r"\'ce", r"\'0a", r"\'ff", r"\'0d",
                 r"\b-123", r"\u1040?", r"\{\}\\", "{\\*one\ntwo}", "\n", "\r\n",
                 "\\\npar", " ", "\t", "{", "}", "\u041e\u0442\u0447\u0435\u0442", "abc123", r"\'N0"]
    text = "".join(rng.choices(fragments, k=5000))
    for pattern, repl in (
        (office._RTF_SKIP, " "),
        (office._RTF_CONTROL, " "),
        (office._RTF_HEX_RUN, lambda m: "<" + m.group() + ">"),
        (office._RTF_HEX, lambda m: bytes([int(m.group(1),16)]).decode("cp1251", errors="replace")),
        (office._RTF_SPACE, " "),
        (re.compile("one.*?two", re.S), "X"),  # unapproved crossing pattern stays legacy
    ):
        for source in (text, text.replace("\n", ""), "", "\n", "\n" * 99):
            assert office._rtf_sub(pattern, repl, source) == pattern.sub(repl, source)


@pytest.mark.parametrize("charset", [b"1251", b"1252", b"99999"])
def test_rtf_actual_large_extractor_exact_and_single_line(tmp_path, monkeypatch, charset):
    body = (b"{\\rtf1\\ansi\\ansicpg" + charset + b"\n{\\*ignored destination\nacross lines}\n"
            + (b"\\pard\\plain\\b Record\\b0 \\'ce\\'f2\\'0a \\{escaped\\}\\\\ \\par\n" * 40000)
            + b"}")
    for name, raw in (("large.rtf", body), ("one-line.rtf", body.replace(b"\n", b" "))):
        path = tmp_path / name
        path.write_bytes(raw)
        with monkeypatch.context() as legacy:
            legacy.setattr(office, "_RTF_SUB_MIN_CHARS", 2**63)
            expected = office.extract_rtf(path)
        assert office.extract_rtf(path) == expected


def test_rtf_small_extractor_same_path(tmp_path: Path):
    path = tmp_path / "small.rtf"
    path.write_bytes(b"{\\rtf1\\ansi Hello\\par world}")
    assert "Hello" in office.extract_rtf(path)
    assert "world" in office.extract_rtf(path)


@pytest.mark.parametrize("codepage,text", [
    (932, "\u65e5\u672c\u8a9e"),
    (936, "\u4e2d\u6587"),
    (949, "\ud55c\uad6d\uc5b4"),
    (950, "\u7e41\u9ad4\u4e2d\u6587"),
    (1361, "\ud55c\uad6d\uc5b4"),
    (65001, "\u041f\u0440\u0438\u0432\u0435\u0442"),
    (1251, "\u041f\u0440\u0438\u0432\u0435\u0442"),
])
def test_rtf_adjacent_hex_escapes_decode_declared_codepage(tmp_path, monkeypatch, codepage, text):
    escaped = "".join(fr"\'{byte:02x}" for byte in text.encode(f"cp{codepage}"))
    path = tmp_path / "multibyte.rtf"
    path.write_bytes((fr"{{\rtf1\ansi\ansicpg{codepage} " + "\n"
                      + escaped + r"\par" + "\n" + escaped + "}").encode("ascii"))
    for threshold in (2**63, 1):
        monkeypatch.setattr(office, "_RTF_SUB_MIN_CHARS", threshold)
        monkeypatch.setattr(office, "_RTF_SUB_TILE", 5)
        assert office.extract_rtf(path).split() == [text, text]


def test_rtf_malformed_multibyte_run_keeps_legacy_byte_fallback(tmp_path):
    path = tmp_path / "malformed.rtf"
    path.write_bytes(rb"{\rtf1\ansi\ansicpg65001 \'e2\'82 trailing}")
    assert office.extract_rtf(path) == "\ufffd\ufffd trailing"
