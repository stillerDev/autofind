"""Outlook .msg extraction via the extract-msg package."""

from __future__ import annotations

from ..config import MAX_FILE_BYTES


def extract_msg(path, max_bytes=MAX_FILE_BYTES):
    """Read an Outlook .msg file and return Subject + From + body text."""
    try:
        import extract_msg
    except ImportError as exc:
        raise RuntimeError("extract-msg package not installed") from exc
    try:
        msg = extract_msg.openMsg(path)
        try:
            parts = []
            subject = str(msg.subject or "")
            sender = str(msg.sender or "")
            if subject:
                parts.append(f"Subject: {subject}")
            if sender:
                parts.append(f"From: {sender}")
            body = str(msg.body or "")
            if body:
                parts.append(body[:max_bytes])
            return chr(10).join(parts)
        finally:
            # A malformed body must not leave the OLE container open.
            msg.close()
    except RuntimeError:
        raise
    except Exception:
        return ""
