"""Text from `.eml` and mbox mail, using only `email` from the standard library.

A mail is worth indexing for its headers as much as its body: "from", "to" and
the subject are the words people remember, and a body that arrives as HTML is
reduced to the text a human would read.
"""

from __future__ import annotations

import base64
import binascii
import codecs
import email
import email.policy
import html
import mailbox
import os
import re
from collections.abc import Callable, Iterator
from email.message import EmailMessage, Message
from email.parser import BytesFeedParser
from pathlib import Path
from typing import cast

MAX_MESSAGES = 200
MAX_BODY_BYTES = 500_000
_MBOX_READ_BYTES = 65536
_PLAIN_PREFIX_MIN_BYTES = 2 * 1024 * 1024
_BASE64_PREFIX_MIN_CHARS = 2 * 1024 * 1024
_BASE64_DATA = re.compile(r"[A-Za-z0-9+/]*")
_PREFIX_ENCODINGS = {"ascii", "utf-8", "utf-8-sig", "cp1251", "iso8859-1"}

_TAG = re.compile(r"<[^>]+>")
_STYLE = re.compile(r"(?is)<(script|style)\b.*?</\1>")


def html_to_text(markup: str) -> str:
    text = _STYLE.sub(" ", markup or "")
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", text)
    text = _TAG.sub(" ", text)
    return re.sub(r"[ \t]+", " ", html.unescape(text)).strip()


def _headers(message: Message) -> str:
    fields = ("Subject", "From", "To", "Cc", "Date")
    rows = []
    for name in fields:
        value = message.get(name)
        if value:
            rows.append(f"{name}: {value}")
    return "\n".join(rows)


def _decode_bytes(data: bytes, charset: str | None) -> str:
    """Decode a body with the declared charset, then the usual 8-bit suspects.

    Old mbox files carry raw UTF-8 or CP1251 with no `Content-Type` at all; the
    mail policy would read those as ASCII and turn every Cyrillic word into a
    replacement character.
    """
    encodings = [charset] if charset else []
    encodings += ["utf-8", "cp1251", "latin-1"]
    for encoding in encodings:
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", "replace")


def _decode_plain_prefix(data: bytes, charset: str | None, budget: int) -> str | None:
    """Strictly decode the same charset ladder, retaining only a stripped prefix.

    We still validate every byte: a malformed UTF-8 suffix can change the
    encoding selected for the entire body. Return None for other codecs so
    their exact existing whole-stream semantics remain untouched.
    """
    def chunks() -> Iterator[tuple[bytes, bool]]:
        for start in range(0, len(data), _MBOX_READ_BYTES):
            end = min(start + _MBOX_READ_BYTES, len(data))
            yield data[start:end], end == len(data)

    return _decode_plain_chunks(chunks, charset, budget)


def _decode_plain_chunks(
    chunks: Callable[[], Iterator[tuple[bytes, bool]]], charset: str | None, budget: int,
) -> str | None:
    if charset:
        try:
            if codecs.lookup(charset).name not in _PREFIX_ENCODINGS:
                return None
        except LookupError:
            return None
    encodings = ([charset] if charset else []) + ["utf-8", "cp1251", "latin-1"]
    for encoding in encodings:
        decoder = codecs.getincrementaldecoder(encoding)(errors="strict")
        prefix: list[str] = []
        kept = total = trailing = 0

        try:
            for raw, final in chunks():
                text = decoder.decode(raw, final=final)
                if not total:
                    text = text.lstrip()
                if not text:
                    continue
                total += len(text)
                trimmed = text.rstrip()
                trailing = len(text) - len(trimmed) if trimmed else trailing + len(text)
                if kept < budget:
                    piece = text[:budget - kept]
                    prefix.append(piece)
                    kept += len(piece)
        except UnicodeDecodeError:
            continue
        return "".join(prefix)[:total - trailing]
    return None


def _base64_attachment_prefix(part: Message, budget: int) -> bytes | None:
    """Strictly validate canonical base64 before decoding a bounded byte prefix.

    Invalid alphabets, padding and unusual MIME payloads must retain the
    standard library's repair/defect semantics, not silently truncate errors.
    Only an ordinary parsed EmailMessage with a large ASCII backing payload
    is eligible; the private attribute is a read-only size/identity guard.
    """
    if type(part) is not EmailMessage or budget <= 0:
        return None
    cte_header = part.get("content-transfer-encoding", "")
    cte = cte_header.cte if hasattr(cte_header, "cte") else str(cte_header).strip().lower()
    if cte != "base64":
        return None
    stored = getattr(part, "_payload", None)
    if (type(stored) is not str or len(stored) < max(_BASE64_PREFIX_MIN_CHARS, budget * 4)
            or not stored.isascii()):
        return None
    encoded = part.get_payload()
    if encoded is not stored:
        return None  # non-ASCII repair/custom behavior is not this fast path
    needed = ((budget + 2) // 3) * 4
    prefix: list[str] = []
    kept = total = padding = 0
    for start in range(0, len(stored), _MBOX_READ_BYTES):
        block = stored[start:start + _MBOX_READ_BYTES].replace("\r", "").replace("\n", "")
        if not block:
            continue
        data = block.rstrip("=")
        if (padding and data) or _BASE64_DATA.fullmatch(data) is None:
            return None
        padding += len(block) - len(data)
        if padding > 2:
            return None
        total += len(block)
        if kept < needed:
            piece = block[:needed - kept]
            prefix.append(piece)
            kept += len(piece)
    if total % 4:
        return None
    try:
        return base64.b64decode("".join(prefix), validate=True)[:budget]
    except (binascii.Error, ValueError):
        return None


def _base64_plain_prefix(part: Message, budget: int) -> str | None:
    """Decode canonical large Base64 text in tiles; preserve full charset validation."""
    if type(part) is not EmailMessage or budget <= 0:
        return None
    stored = getattr(part, "_payload", None)
    if (type(stored) is not str or len(stored) < max(_BASE64_PREFIX_MIN_CHARS, budget * 4)
            or not stored.isascii()):
        return None
    header = part.get("content-transfer-encoding", "")
    cte = header.cte if hasattr(header, "cte") else str(header).strip().lower()
    if cte != "base64" or part.get_payload() is not stored:
        return None

    def chunks() -> Iterator[tuple[bytes, bool]]:
        carry = ""
        decoded_bytes = 0
        for start in range(0, len(stored), _MBOX_READ_BYTES):
            block = carry + stored[start:start + _MBOX_READ_BYTES].replace("\r", "").replace("\n", "")
            # Keep one full quartet until the next input tile, so any padding
            # before that final quartet is invalid even across a tile boundary.
            end = max(0, ((len(block) - 4) // 4) * 4)
            carry = block[end:]
            if end:
                prefix = block[:end]
                if "=" in prefix:
                    raise binascii.Error("nonfinal padding")
                decoded = base64.b64decode(prefix, validate=True)
                decoded_bytes += len(decoded)
                yield decoded, False
        final = base64.b64decode(carry, validate=True)
        if len(carry) % 4 or len(carry) - len(carry.rstrip("=")) > 2:
            raise binascii.Error("noncanonical padding")
        if decoded_bytes + len(final) < max(_PLAIN_PREFIX_MIN_BYTES, budget * 2):
            raise binascii.Error("decoded body below streaming threshold")
        yield final, True

    try:
        return _decode_plain_chunks(chunks, part.get_content_charset(), budget)
    except (binascii.Error, ValueError):
        return None  # preserve repair, defects and unusual codecs via legacy path


def _body(message: Message, budget: int) -> str:
    parts: list[str] = []
    for part in message.walk():
        if part.get_content_maintype() == "multipart":
            continue
        try:
            disposition = part.get_content_disposition()
        except AttributeError:
            disposition = None
        if disposition == "attachment":
            name = part.get_filename() or ""
            if Path(name).suffix.lower() in {".txt", ".md", ".csv", ".log"}:
                payload = _base64_attachment_prefix(part, budget)
                if payload is None:
                    payload = cast(bytes, part.get_payload(decode=True) or b"")
                try:
                    prefix = payload[:budget]
                    # Attachment byte cap stays the same. Honor its declared
                    # text encoding without letting a truncated final character
                    # switch the whole prefix to a guessed encoding.
                    try:
                        attachment_text = prefix.decode(part.get_content_charset() or "utf-8", "replace")
                    except (LookupError, UnicodeError):
                        attachment_text = prefix.decode("utf-8", "replace")
                    parts.append(attachment_text)
                except Exception:
                    pass
            continue
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        if ctype == "text/plain":
            bounded = _base64_plain_prefix(part, budget)
            if bounded is not None:
                if bounded:
                    parts.append(bounded)
                if sum(len(item) for item in parts) >= budget:
                    break
                continue
        raw = part.get_payload(decode=True)
        if raw:
            charset = part.get_content_charset()
            content = None
            if (ctype == "text/plain" and budget > 0
                    and len(raw) >= max(_PLAIN_PREFIX_MIN_BYTES, budget * 2)):
                content = _decode_plain_prefix(cast(bytes, raw), charset, budget)
                if content is not None:
                    # Even if the source is much longer, a full prefix reaches
                    # the same body cap. An empty prefix is a whitespace-only body.
                    if content:
                        parts.append(content)
                    if sum(len(item) for item in parts) >= budget:
                        break
                    continue
            content = _decode_bytes(cast(bytes, raw), charset)
        else:
            try:
                content = cast(EmailMessage, part).get_content()
            except (KeyError, LookupError, UnicodeDecodeError, AttributeError):
                continue
        if not isinstance(content, str):
            continue
        if ctype == "text/html":
            content = html_to_text(content)
        if content.strip():
            parts.append(content.strip())
        if sum(len(item) for item in parts) >= budget:
            break
    return "\n\n".join(parts)[:budget]


def _message_text(message: Message) -> str:
    headers = _headers(message)
    body = _body(message, MAX_BODY_BYTES)
    return "\n".join(part for part in (headers, body) if part)


def extract_eml(path: str | Path, max_bytes: int = MAX_BODY_BYTES) -> str:
    with open(path, "rb") as handle:
        message = email.message_from_binary_file(handle, policy=email.policy.default)
    return _message_text(message)[: int(max_bytes)]


def _mbox_text_stream(box: mailbox.mbox, key: int | str) -> str:
    """Feed the same bytes as get_bytes(), without a full raw mail copy."""
    parser = BytesFeedParser(policy=email.policy.default)
    linesep = os.linesep.encode("ascii")
    carry = b""
    # CPython mbox keys are integers; typeshed annotates them as str.
    with box.get_file(cast(str, key)) as handle:
        while chunk := handle.read(_MBOX_READ_BYTES):
            data = carry + chunk
            carry = b""
            # mailbox.get_bytes normalizes the host newline. Keep a trailing
            # CR until the next chunk so a split Windows CRLF is normalized
            # identically, but preserve standalone CR and POSIX CRLF.
            if linesep == b"\r\n" and data.endswith(b"\r"):
                data, carry = data[:-1], data[-1:]
            parser.feed(data.replace(linesep, b"\n"))
        if carry:
            parser.feed(carry)
    return _message_text(parser.close())


def extract_mbox(path: str | Path, max_bytes: int = MAX_BODY_BYTES) -> str:
    blocks: list[str] = []
    total = 0
    try:
        # A mailbox may disappear after the scanner sees it. Opening for
        # extraction must never recreate that missing input as an empty file.
        box = mailbox.mbox(str(path), create=False)
    except mailbox.NoSuchMailboxError:
        return ""
    stream = os.environ.get("AUTOFIND_STREAM_MBOX_PARSE", "0") == "1"
    try:
        for index, key in enumerate(box.iterkeys() if stream else box.keys()):
            if index >= MAX_MESSAGES or total >= max_bytes:
                break
            try:
                # Re-parse with the modern policy: the mailbox's own message
                # class cannot decode a non-ASCII subject or a quoted-printable
                # body, and a mail that arrives as question marks is not text.
                if stream:
                    text = _mbox_text_stream(box, key)
                else:
                    message = email.message_from_bytes(
                        box.get_bytes(key) or b"", policy=email.policy.default
                    )
                    text = _message_text(message)
            except Exception:
                continue
            if not text:
                continue
            blocks.append(text)
            total += len(text)
    finally:
        try:
            box.close()
        except Exception:
            pass
    return "\n\n".join(blocks)[: int(max_bytes)]


def extract_email(path: str | Path, max_bytes: int = MAX_BODY_BYTES) -> str:
    suffix = Path(path).suffix.lower()
    if suffix == ".mbox":
        return extract_mbox(path, max_bytes)
    if suffix == ".msg":
        from .msgoutlook import extract_msg

        return extract_msg(path, max_bytes)
    return extract_eml(path, max_bytes)
