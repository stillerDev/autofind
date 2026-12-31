"""Lazy CSV physical lines preserve StringIO, decoding and byte-cap semantics."""
from __future__ import annotations

import hashlib
import io
import random
from unittest import mock

import pytest

from core.extract import delimited


@pytest.mark.parametrize("text", ["", "\n", "\r", "\r\n", "a\rb\n", "a\r\nb\n\n",
                                  '"a\nb",c\r\n', "\u0421\u0447\u0435\u0442\n\u6c49\u5b57"])
def test_physical_lines_exact_stringio_prefix(text):
    for stop in range(len(text)+1):
        assert list(delimited._physical_lines(text, stop)) == list(io.StringIO(text[:stop]))


def test_random_mixed_newlines_quotes_and_truncated_prefix_parity(monkeypatch):
    monkeypatch.setattr(delimited, "_STREAM_DELIMITED_MIN_CHARS", 0)
    rng = random.Random(2027)
    samples = [
        b"column,other\r\n\"multi\r\nline\",2\r\nlast,3\r\n",
        b"column\tother\n\"one\r\ntwo\"\t3\n",
        b"column;other\r\n\"double \"\"quote\"\"\";3\r\n",
        b"\xef\xbb\xbfheader,value\n\xff,3\n",
        b"header,value\n\x00,3\n",
        b"\xff\xfeh\x00e\x00a\x00d\x00,\x00x\x00\n\x00\xff",
        "\ufeff\u0421\u0447\u0435\u0442,value\n\u6c49\u5b57,2\r\n".encode("utf-16"),
        "\u2003\u00a0\n\t \r\n".encode("utf-8"),
    ]
    alphabet = ',;\t"\r\n  ab12\u0421\u0447\u6c49\u5b57'
    samples.extend("".join(rng.choices(alphabet, k=rng.randrange(0, 100))).encode("utf-8")
                   for _ in range(250))
    for sample in samples:
        suffix = rng.choice(("data.csv", "data.tsv"))
        budget = rng.randrange(0, 150)
        head = rng.choice((0, 1, 2, 200))
        for truncated in (False, True):
            monkeypatch.setenv("AUTOFIND_STREAM_DELIMITED_LINES", "0")
            expected = delimited._extract_delimited_data(suffix, sample, truncated, budget, head)
            monkeypatch.setenv("AUTOFIND_STREAM_DELIMITED_LINES", "1")
            assert delimited._extract_delimited_data(suffix, sample, truncated, budget, head) == expected


def test_actual_digest_and_utf16_csv_caps(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.csv"
    text = 'header,amount,note\r\n\u0421\u0447\u0435\u0442,1,"multi\r\nline"\r\n\u6c49\u5b57,2,"quote ""here"""\r\n' * 40
    path.write_bytes(text.encode("utf-16"))
    raw = path.read_bytes()
    monkeypatch.setattr(delimited, "_STREAM_DELIMITED_MIN_CHARS", 0)
    for cap in (0, 1, 2, 3, 32, 127, 128, len(raw)-2, len(raw), len(raw)+10):
        monkeypatch.setenv("AUTOFIND_STREAM_DELIMITED_LINES", "0")
        expected = delimited.extract_delimited_with_digest(path, cap)
        monkeypatch.setenv("AUTOFIND_STREAM_DELIMITED_LINES", "1")
        assert delimited.extract_delimited_with_digest(path, cap) == expected
        assert expected[0] == hashlib.sha256(raw).digest()


def test_large_mode_uses_stringio_only_for_sniff_and_small_mode_unchanged(monkeypatch):
    monkeypatch.setattr(delimited, "_STREAM_DELIMITED_MIN_CHARS", 1)
    data = b"header,value\n" + b"Invoice,1\n" * 10000
    monkeypatch.setenv("AUTOFIND_STREAM_DELIMITED_LINES", "0")
    expected = delimited._extract_delimited_data("data.csv", data, False, len(data), 200)
    monkeypatch.setenv("AUTOFIND_STREAM_DELIMITED_LINES", "1")
    original = io.StringIO

    def sniff_only(text, *args, **kwargs):
        assert len(text) <= delimited.SNIFF_BYTES
        return original(text, *args, **kwargs)

    with mock.patch.object(delimited.io, "StringIO", side_effect=sniff_only):
        assert delimited._extract_delimited_data("data.csv", data, False, len(data), 200) == expected
    monkeypatch.setattr(delimited, "_STREAM_DELIMITED_MIN_CHARS", len(data)+1)
    with mock.patch.object(delimited, "_physical_lines", side_effect=AssertionError("small path changed")):
        assert delimited._extract_delimited_data("data.csv", data, False, len(data), 200) == expected
