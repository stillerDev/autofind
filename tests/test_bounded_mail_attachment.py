"""Bound canonical attachment decoding without hiding malformed MIME defects."""
import base64
import email.policy
from email.message import EmailMessage
from unittest.mock import patch

import pytest

from core.extract import email as extract


def _attachment(encoded, *, policy=email.policy.default):
    part = EmailMessage(policy=policy)
    part["Content-Type"] = "text/plain"
    part["Content-Transfer-Encoding"] = "base64"
    part["Content-Disposition"] = 'attachment; filename="notes.txt"'
    part.set_payload(encoded)
    return part


def test_canonical_prefix_exact_across_lines_budgets_padding_and_utf8(monkeypatch):
    monkeypatch.setattr(extract, "_BASE64_PREFIX_MIN_CHARS", 1)
    for size in (201, 202, 203):
        data = ("\u043e\u0442\u0447\u0435\u0442 \u6c49\u5b57 \U0001f600\n".encode("utf-8") * 30)[:size]
        encoded = base64.b64encode(data).decode("ascii")
        for sep in ("", "\r\n", "\r", "\n"):
            folded = sep.join(encoded[i:i + 11] for i in range(0, len(encoded), 11)) + sep
            for tile in (5, 7, 17, 64):
                monkeypatch.setattr(extract, "_MBOX_READ_BYTES", tile)
                part = _attachment(folded)
                expected = part.get_payload(decode=True)
                for budget in (1, 2, 3, 4, 17, 20):
                    assert extract._base64_attachment_prefix(part, budget) == expected[:budget]
                assert not part.defects


@pytest.mark.parametrize("suffix", ["!", "=A", "===", "A", " AA", "\x0b", "\u00e9"])
def test_malformed_suffix_uses_original_repair_and_defect_semantics(monkeypatch, suffix):
    monkeypatch.setattr(extract, "_BASE64_PREFIX_MIN_CHARS", 1)
    monkeypatch.setattr(extract, "_MBOX_READ_BYTES", 7)
    encoded = base64.b64encode(b"some UTF8 text attachment. " * 20).decode("ascii") + suffix
    part = _attachment(encoded)
    assert extract._base64_attachment_prefix(part, 8) is None
    reference = _attachment(encoded)
    with patch.object(extract, "_base64_attachment_prefix", return_value=None):
        expected = extract._body(reference, 8)
    assert extract._body(part, 8) == expected
    assert [type(defect) for defect in part.defects] == [type(defect) for defect in reference.defects]


def test_strict_policy_invalid_tail_still_raises(monkeypatch):
    monkeypatch.setattr(extract, "_BASE64_PREFIX_MIN_CHARS", 1)
    encoded = base64.b64encode(b"attachment" * 50).decode("ascii") + "!"
    part = _attachment(encoded, policy=email.policy.strict)
    with pytest.raises(email.errors.MessageDefect):
        extract._body(part, 8)


def test_small_nonbase64_and_subclass_stay_on_original_path(monkeypatch):
    part = _attachment("YWJjZA==")
    assert extract._base64_attachment_prefix(part, 1) is None
    monkeypatch.setattr(extract, "_BASE64_PREFIX_MIN_CHARS", 1)
    part.replace_header("Content-Transfer-Encoding", "quoted-printable")
    assert extract._base64_attachment_prefix(part, 1) is None
    assert extract._base64_attachment_prefix(part, 0) is None

    class CustomMessage(EmailMessage):
        pass

    custom = CustomMessage()
    custom["Content-Transfer-Encoding"] = "base64"
    custom.set_payload("YWJjZA==" * 100)
    assert extract._base64_attachment_prefix(custom, 1) is None


def test_real_multipart_message_keeps_attachment_order_and_body_cap(monkeypatch):
    monkeypatch.setattr(extract, "_BASE64_PREFIX_MIN_CHARS", 1)
    raw = "\u043e\u0442\u0447\u0435\u0442 \U0001f600".encode("utf-8") * 100_000
    message = EmailMessage(policy=email.policy.SMTP)
    message["Subject"] = "Synthetic attachment fixture"
    message.set_content("First primary body")
    message.add_attachment(raw, maintype="text", subtype="plain", filename="notes.txt", cte="base64")
    message.add_attachment(b"Second attachment", maintype="text", subtype="plain", filename="more.log")
    blob = message.as_bytes()
    first = email.message_from_bytes(blob, policy=email.policy.default)
    second = email.message_from_bytes(blob, policy=email.policy.default)
    with patch.object(extract, "_base64_attachment_prefix", return_value=None):
        expected = extract._message_text(first)
    assert extract._message_text(second) == expected
    assert "First primary body" in expected
    assert "\u043e\u0442\u0447\u0435\u0442" in expected
