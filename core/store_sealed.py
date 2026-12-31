"""Encryption adapters for sealed image fields and OCR text."""

from __future__ import annotations

from . import vault as vault_mod


def _vault_or_raise():
    vault = vault_mod.current()
    if vault is None:
        raise vault_mod.VaultError(
            "the index is sealed but the vault key is not loaded"
        )
    return vault


def seal_pair(sealed: bool, thumb: bytes | None, ocr_text: str | None) -> tuple:
    if not sealed:
        return thumb, ocr_text
    vault = _vault_or_raise()
    sealed_thumb = vault.seal(thumb) if thumb else thumb
    sealed_ocr = vault.seal(ocr_text.encode("utf-8")) if ocr_text else ocr_text
    return sealed_thumb, sealed_ocr


def seal_optional_text(sealed: bool, value):
    if not sealed or not value:
        return value
    return _vault_or_raise().seal(value.encode("utf-8"))


def unseal_text(value) -> str:
    if isinstance(value, (bytes, bytearray)) and vault_mod.Vault.is_sealed(value):
        return _vault_or_raise().open_bytes(bytes(value)).decode("utf-8", "replace")
    return value


def open_blob(blob: bytes) -> bytes:
    if vault_mod.Vault.is_sealed(blob):
        return _vault_or_raise().open_bytes(blob)
    return blob
