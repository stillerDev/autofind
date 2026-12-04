"""Detached Ed25519 signature for the release checksum file.

Windows Authenticode needs a paid code-signing certificate, which this project
does not have, so the installer itself cannot be signed here. The *update
channel* can still be authenticated: ``SHA256SUMS`` is signed with a release
key and the updater refuses a checksum file whose signature does not verify
against the public key pinned in the build.

What this buys: an attacker who can replace the release asset (or the CDN
answer) can no longer swap in a different binary together with a matching
``SHA256SUMS`` — the signature will not match. What it does not buy: a
signature cannot make Windows SmartScreen trust the executable; that still
requires Authenticode.
"""

from __future__ import annotations

import base64
from pathlib import Path

SIG_NAME = "SHA256SUMS.sig"
KEY_FILE = "release-key.pem"


class SignatureError(RuntimeError):
    """The checksum file is not signed by the pinned release key."""


def _crypto():
    """Import the crypto primitives lazily: a CLI search must not pay for it."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )

    return serialization, Ed25519PrivateKey, Ed25519PublicKey


def generate(key_path: Path) -> str:
    """Create a release key pair, write the private half, return the public half.

    The public half is base64 (32 bytes) and belongs in ``core/release_key.py``.
    The private half must never be committed; it stays on the release machine.
    """
    serialization, Ed25519PrivateKey, _ = _crypto()
    private = Ed25519PrivateKey.generate()
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_bytes(
        private.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    try:
        key_path.chmod(0o600)
    except OSError:
        pass
    return public_key_b64(key_path)


def public_key_b64(key_path: Path) -> str:
    serialization, _, _ = _crypto()
    private = _load_private(key_path)
    raw = private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return base64.b64encode(raw).decode("ascii")


def _load_private(key_path: Path):
    serialization, _, _ = _crypto()
    return serialization.load_pem_private_key(key_path.read_bytes(), password=None)


def sign_bytes(data: bytes, key_path: Path) -> str:
    """Detached signature of ``data`` as base64 text (64 bytes)."""
    private = _load_private(key_path)
    return base64.b64encode(private.sign(data)).decode("ascii")


def verify_bytes(data: bytes, signature_b64: str, public_key_b64_text: str) -> bool:
    """True when ``signature_b64`` is a valid signature of ``data``.

    Any decoding problem is a failed verification, never an exception: a
    malformed signature is exactly what an attacker would send.
    """
    if not public_key_b64_text or not signature_b64:
        return False
    _, _, Ed25519PublicKey = _crypto()
    try:
        raw_key = base64.b64decode(public_key_b64_text, validate=True)
        raw_sig = base64.b64decode(signature_b64, validate=True)
        Ed25519PublicKey.from_public_bytes(raw_key).verify(raw_sig, data)
    except Exception:
        return False
    return True


def verify_sums(sums_text: bytes, signature_b64: str, public_key_b64_text: str) -> bool:
    """Convenience wrapper: the signature covers the exact checksum file bytes."""
    return verify_bytes(sums_text, signature_b64, public_key_b64_text)
