from __future__ import annotations

import base64
import random
from email import message_from_bytes, policy
from email.message import EmailMessage

import pytest

from core.extract import email as extract


@pytest.mark.parametrize("encoding", [None, "utf-8", "utf-8-sig", "ASCII", "cp1251", "latin-1"])
def test_plain_prefix_validates_full_encoding_ladder(encoding, monkeypatch):
    monkeypatch.setattr(extract, "_MBOX_READ_BYTES", 7)
    payloads = [
        b" \t\r\n" * 50,
        b" " * 41 + b"start" + b" " * 95 + b"finish\n\t ",
        b"\xef\xbb\xbf" + (" \u041f\u0440\u0438\u0432\u0435\u0442 \u6c49\u5b57 \U0001f600\u00a0" * 20).encode(),
        b"ascii " * 101 + b"\xe2\x82",  # invalid final UTF-8 code point
        b"\xc3\xa9" * 41 + b"\xff\x98",  # UTF-8 and CP1251 both fail at tail
        b"\t" * 20 + b"hello\tworld" + b"\r\n" * 90,
    ]
    rng = random.Random(2027)
    for _ in range(100):
        payloads.append(rng.randbytes(rng.randrange(1, 150)))
    for raw in payloads:
        expected = extract._decode_bytes(raw, encoding).strip()
        for limit in (1, 7, 11, 33, 1000):
            assert extract._decode_plain_prefix(raw, encoding, limit) == expected[:limit]


def _plain_part(raw: bytes, charset: str = "utf-8"):
    header = (
        f"MIME-Version: 1.0\r\nContent-Type: text/plain; charset={charset}\r\n"
        "Content-Transfer-Encoding: base64\r\n\r\n"
    ).encode("ascii")
    return message_from_bytes(header + base64.encodebytes(raw), policy=policy.default)


def test_plain_prefix_body_join_preserves_whitespace_and_mime_order(monkeypatch):
    root = EmailMessage(policy=policy.default)
    root.make_mixed()
    root.add_attachment(b"attachment\n", maintype="text", subtype="plain", filename="log.txt")
    root.attach(_plain_part(b" " * 300))  # whitespace-only must not end the body early
    root.attach(_plain_part(b"  alpha " + b" " * 200 + b"end"))
    tail = EmailMessage(policy=policy.default)
    tail.set_content("must not appear before cap", subtype="html")
    root.attach(tail)
    # The retained prefix must keep whitespace that would be internal in the
    # full body (stripping the shortened prefix would change the result).
    monkeypatch.setattr(extract, "_PLAIN_PREFIX_MIN_BYTES", 10**9)
    expected = extract._body(root, 70)
    monkeypatch.setattr(extract, "_PLAIN_PREFIX_MIN_BYTES", 1)
    assert extract._body(root, 70) == expected
    assert expected.endswith(" ")
    assert expected.startswith("attachment\n\n\nalpha")


def test_plain_prefix_unknown_and_stateful_charsets_use_legacy(monkeypatch):
    monkeypatch.setattr(extract, "_PLAIN_PREFIX_MIN_BYTES", 1)
    for charset, raw in (
        ("utf-16", (" \u041e\u0442\u0447\u0435\u0442 " * 100).encode("utf-16")),
        ("nonexistent-charset", b" hello " * 100),
        ("koi8-r", (" \u041e\u0442\u0447\u0435\u0442 " * 100).encode("koi8-r")),
    ):
        assert extract._decode_plain_prefix(raw, charset, 100) is None
        msg = _plain_part(raw, charset)
        assert extract._body(msg, 100) == extract._decode_bytes(raw, charset).strip()[:100]


def test_plain_prefix_actual_large_eml_and_short_control(tmp_path, monkeypatch):
    raw = b" report " * 400_000 + b"\xc3\xa9\xff\x98\n"
    path = tmp_path / "large.eml"
    msg = _plain_part(raw)
    msg["Subject"] = "Synthetic archive"
    path.write_bytes(msg.as_bytes(policy=policy.SMTP))
    with monkeypatch.context() as legacy:
        legacy.setattr(extract, "_PLAIN_PREFIX_MIN_BYTES", 2**63)
        expected = extract.extract_eml(path)
    assert extract.extract_eml(path) == expected
    small = _plain_part(b" a small message \t")
    monkeypatch.setattr(extract, "_decode_plain_prefix", lambda *_: pytest.fail("small body took bounded path"))
    assert extract._body(small, extract.MAX_BODY_BYTES) == "a small message"



@pytest.mark.parametrize("charset", ["windows-1251", "utf-16"])
def test_declared_text_attachment_charset_is_preserved_in_eml(tmp_path, charset):
    attachment = "\u0421\u0447\u0435\u0442 \u0438 \u043e\u0442\u0447\u0435\u0442 42"
    root = EmailMessage(policy=policy.default)
    root["Subject"] = "Synthetic message"
    root.set_content("fixture body")
    # Explicit base64 avoids a serializer's newline normalization of an
    # already encoded UTF-16 byte stream.
    part = _plain_part(attachment.encode(charset), charset)
    part.add_header("Content-Disposition", "attachment", filename="notes.txt")
    root.make_mixed()
    root.attach(part)
    path = tmp_path / "synthetic.eml"
    path.write_bytes(root.as_bytes(policy=policy.SMTP))
    extracted = extract.extract_eml(path)
    assert attachment in extracted
    assert "\ufffd" not in extracted


def test_undeclared_attachment_retains_legacy_utf8_replacement_on_byte_cap():
    root = EmailMessage(policy=policy.default)
    root.make_mixed()
    root.add_attachment("a\u00e9".encode("utf-8"), maintype="text", subtype="plain", filename="notes.txt")
    assert extract._body(root, 2) == "a\ufffd"



@pytest.mark.parametrize("charset,raw,budget,expected", [
    ("windows-1251", "\u0421\u0447\u0435\u0442 ".encode("cp1251") * 500000, 40,
     "\u0421\u0447\u0435\u0442 " * 8),
    ("utf-16", "abc".encode("utf-16"), 3, "\ufffd"),
    ("utf-8", "a\u00e9".encode("utf-8"), 2, "a\ufffd"),
    ("unknown-charset", "a\u00e9".encode("utf-8"), 2, "a\ufffd"),
], ids=["large-cp1251", "utf16-cut", "utf8-cut", "unknown"])
def test_text_attachment_decoding_preserves_existing_byte_prefix(charset, raw, budget, expected):
    part = _plain_part(raw, charset)
    part.add_header("Content-Disposition", "attachment", filename="notes.txt")
    assert extract._body(part, budget) == expected

@pytest.mark.parametrize("tile", [7, 23, 65536])
@pytest.mark.parametrize("charset", ["utf-8", "utf-8-sig", "ascii", "cp1251", "latin-1"])
def test_base64_plain_prefix_matches_full_body(tile, charset, monkeypatch):
    monkeypatch.setattr(extract, "_MBOX_READ_BYTES", tile)
    monkeypatch.setattr(extract, "_PLAIN_PREFIX_MIN_BYTES", 1)
    monkeypatch.setattr(extract, "_BASE64_PREFIX_MIN_CHARS", 1)
    payloads = [
        b" " * 1000,
        b"   alpha " + b" " * 500 + b"tail\n ",
        (" \u041f\u0440\u0438\u0432\u0435\u0442 \u00a0\u6c49\U0001f600\n" * 100).encode(),
        b"\xef\xbb\xbf" + b" report " * 200,
        b"\xc3\xa9" * 500 + b"\xe2\x82",
        b"\xc3\xa9" * 500 + b"\xff\x98",
        b"\xe0" * 500 + b"  xyz",
    ]
    for raw in payloads:
        part = _plain_part(raw, charset)
        expected = extract._decode_bytes(raw, charset).strip()[:40]
        assert extract._base64_plain_prefix(part, 40) == expected
        assert extract._body(part, 40) == expected
        assert not part.defects


@pytest.mark.parametrize("suffix", ["%", "=AAAA", "====", "A", " \t"])
def test_base64_plain_prefix_preserves_malformed_fallback(suffix, monkeypatch):
    monkeypatch.setattr(extract, "_MBOX_READ_BYTES", 17)
    monkeypatch.setattr(extract, "_PLAIN_PREFIX_MIN_BYTES", 1)
    monkeypatch.setattr(extract, "_BASE64_PREFIX_MIN_CHARS", 1)
    msg = _plain_part(b"hello " * 100)
    msg.set_payload(msg.get_payload() + suffix)
    assert extract._base64_plain_prefix(msg, 10) is None
    with monkeypatch.context() as legacy:
        legacy.setattr(extract, "_base64_plain_prefix", lambda *_: None)
        expected = extract._body(msg, 10)
        defects = [type(defect) for defect in msg.defects]
    msg.defects.clear()
    assert extract._body(msg, 10) == expected
    assert [type(defect) for defect in msg.defects] == defects


def test_base64_plain_prefix_skips_unknown_codec_and_unusually_short_payload(monkeypatch):
    monkeypatch.setattr(extract, "_BASE64_PREFIX_MIN_CHARS", 1)
    monkeypatch.setattr(extract, "_PLAIN_PREFIX_MIN_BYTES", 1)
    assert extract._base64_plain_prefix(_plain_part(b"hello " * 100, "utf-16"), 10) is None
    part = _plain_part(b"x")
    part.set_payload("\n" * 1000 + part.get_payload())
    assert extract._base64_plain_prefix(part, 10) is None
    assert extract._body(part, 10) == "x"
