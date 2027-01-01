"""Mbox streaming keeps the same byte/newline semantics and MIME output."""
from __future__ import annotations

import email.policy
import mailbox
from email.message import EmailMessage
from unittest import mock

import pytest

from core.extract import email as mail


def _write_box(path):
    msg = EmailMessage(policy=email.policy.SMTP)
    msg["Subject"] = "\u0421\u0447\u0435\u0442 \u6c49\u5b57"
    msg["From"] = "accounts@example.invalid"
    msg["To"] = "receiver@example.invalid"
    msg.set_content("First line\nSecond line \u0421\u0447\u0435\u0442\n", cte="quoted-printable")
    msg.add_alternative("<p>HTML body</p><p>More</p>", subtype="html")
    msg.add_attachment(b"Text attachment \xe2\x82\xac\r\nnext", maintype="text",
                       subtype="plain", filename="note.txt")
    msg.add_attachment(b"ignored binary payload\x00", maintype="application",
                       subtype="octet-stream", filename="skip.bin")
    forwarded = EmailMessage(policy=email.policy.SMTP)
    forwarded["Subject"] = "Forwarded"
    forwarded.set_content("Nested message text")
    msg.add_attachment(forwarded)

    legacy = (b"Subject: Legacy\nFrom: old@example.invalid\n\n"
              + "\u0421\u0447\u0435\u0442 \u0442\u0435\u0441\u0442".encode("cp1251")
              + b"\rstandalone CR\nLF body\r\nCRLF body\r")
    malformed = (b"Subject: Broken MIME\r\nMIME-Version: 1.0\r\n"
                 b"Content-Type: multipart/mixed; boundary=broken\r\n\r\n"
                 b"--broken\r\nContent-Type: text/plain\r\n\r\npartial body\r\n")
    with path.open("wb") as out:
        for raw in (msg.as_bytes(policy=email.policy.SMTP), legacy, malformed):
            out.write(b"From sender@example.invalid Tue Dec 29 10:00:00 2026\r\n")
            out.write(raw)
            out.write(b"\r\n\r\n")


@pytest.mark.parametrize("linesep", ["\n", "\r\n"])
@pytest.mark.parametrize("read_bytes", [1, 2, 7, 65536])
def test_split_newlines_mime_and_legacy_exact(tmp_path, monkeypatch, linesep, read_bytes):
    path = tmp_path / "synthetic.mbox"
    _write_box(path)
    monkeypatch.setattr(mail.os, "linesep", linesep)
    monkeypatch.setattr(mailbox, "linesep", linesep.encode("ascii"))
    monkeypatch.setattr(mail, "_MBOX_READ_BYTES", read_bytes)
    monkeypatch.setenv("AUTOFIND_STREAM_MBOX_PARSE", "0")
    expected = mail.extract_mbox(path)
    assert "\u0421\u0447\u0435\u0442" in expected
    assert "Text attachment" in expected and "ignored binary" not in expected
    assert "Nested message text" in expected and "partial body" in expected
    monkeypatch.setenv("AUTOFIND_STREAM_MBOX_PARSE", "1")
    assert mail.extract_mbox(path) == expected
    path.unlink()


def test_streaming_bypasses_whole_message_bytes_and_preserves_caps(tmp_path, monkeypatch):
    path = tmp_path / "caps.mbox"
    _write_box(path)
    monkeypatch.setattr(mail, "MAX_MESSAGES", 2)
    monkeypatch.setenv("AUTOFIND_STREAM_MBOX_PARSE", "0")
    expected = [mail.extract_mbox(path, budget) for budget in (0, 70, 500000)]
    monkeypatch.setenv("AUTOFIND_STREAM_MBOX_PARSE", "1")
    with (mock.patch.object(mailbox.mbox, "keys", side_effect=AssertionError("full key list")),
          mock.patch.object(mailbox.mbox, "get_bytes", side_effect=AssertionError("full mail bytes"))):
        assert [mail.extract_mbox(path, budget) for budget in (0, 70, 500000)] == expected
    assert "Broken MIME" not in expected[-1]
    path.unlink()

def test_missing_mbox_read_does_not_create_file(tmp_path, monkeypatch):
    for stream in ("0", "1"):
        monkeypatch.setenv("AUTOFIND_STREAM_MBOX_PARSE", stream)
        path = tmp_path / f"disappeared-{stream}.mbox"
        # Simulate the scanner seeing a mailbox that disappears before extraction.
        path.write_bytes(b"")
        path.unlink()
        assert mail.extract_mbox(path) == ""
        assert not path.exists()
        missing_parent = tmp_path / "absent" / "mail.mbox"
        assert mail.extract_mbox(missing_parent) == ""
        assert not missing_parent.parent.exists()


def test_existing_empty_mbox_is_read_without_rewriting(tmp_path, monkeypatch):
    path = tmp_path / "empty.mbox"
    path.write_bytes(b"")
    original = path.stat()
    for stream in ("0", "1"):
        monkeypatch.setenv("AUTOFIND_STREAM_MBOX_PARSE", stream)
        assert mail.extract_mbox(path) == ""
        assert path.read_bytes() == b""
        assert path.stat().st_mtime_ns == original.st_mtime_ns
