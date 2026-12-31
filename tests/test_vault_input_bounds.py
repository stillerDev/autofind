"""Malformed/imported vault keys must not crash or consume unbounded resources."""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from core import vault, vault_service


def portable_file(home, kdf, params, *, salt=b"s" * 16, payload=None):
    if payload is None:
        payload = vault.MAGIC + b"\x00" * 60
    header = json.dumps({
        "kdf": kdf,
        "params": params,
        "salt": base64.b64encode(salt).decode("ascii"),
    }, separators=(",", ":")).encode()
    vault.key_path(home).write_bytes(vault.KEY_MAGIC_V2 + header + b" " + base64.b64encode(payload))


@pytest.mark.parametrize("kdf,params", [
    ("argon2id", {"time_cost": 4, "memory_cost": 2 ** 31, "parallelism": 2}),
    ("argon2id", {"time_cost": 2 ** 31, "memory_cost": 262144, "parallelism": 2}),
    ("scrypt", {"n": 2 ** 30, "r": 8, "p": 1}),
    ("scrypt", {"n": 2 ** 17, "r": 8, "p": 2 ** 30}),
    ("scrypt", {"n": "not-an-integer", "r": 8, "p": 1}),
    ("argon2id", {"time_cost": 4, "memory_cost": 262144}),
])
def test_bad_kdf_header_is_rejected_before_derivation(tmp_path, monkeypatch, kdf, params):
    portable_file(tmp_path, kdf, params)

    def forbidden(*args, **kwargs):
        pytest.fail("unvalidated KDF parameters reached expensive derivation")

    # Mock both primitive entry points; the test never allocates the malformed
    # key's requested memory, even on the pre-fix code.
    monkeypatch.setattr(vault.hashlib, "scrypt", forbidden)
    if kdf == "argon2id":
        # Fake the optional module so this guard is exercised even when the
        # environment uses production scrypt fallback instead.
        argon = ModuleType("argon2.low_level")
        argon.Type = SimpleNamespace(ID=1)
        argon.hash_secret_raw = forbidden
        monkeypatch.setitem(sys.modules, "argon2.low_level", argon)
    with pytest.raises(vault.VaultError):
        vault.load(tmp_path, "synthetic passphrase")


@pytest.mark.parametrize("body", [
    vault.KEY_MAGIC + b"not valid base64!",
    vault.KEY_MAGIC_V2 + b"[] garbage",
    vault.KEY_MAGIC_V2 + b'{"kdf":"scrypt","params":{},"salt":"bad!"} invalid!',
])
def test_malformed_key_normalizes_to_vault_error(tmp_path, body):
    vault.key_path(tmp_path).write_bytes(body)
    with pytest.raises(vault.VaultError):
        vault.load(tmp_path, "synthetic passphrase")


def test_key_mode_load_and_current_binding_do_not_use_unbounded_read(tmp_path, monkeypatch):
    cap = getattr(vault, "MAX_KEY_FILE_BYTES", 64 * 1024)
    vault.key_path(tmp_path).write_bytes(vault.KEY_MAGIC_V2 + b" " * (cap + 1))

    def forbidden(self):
        pytest.fail("key access attempted an unbounded Path.read_bytes")

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    # Mode still identifies the format from only its prefix, but an oversized
    # key must not be loaded or accepted by the current-key binding.
    assert vault.key_mode(tmp_path) == "passphrase"
    with pytest.raises(vault.VaultError):
        vault.load(tmp_path, "synthetic passphrase")
    assert vault.current_for(tmp_path) is None


def test_bad_micro_header_does_not_break_vault_status(tmp_path):
    vault.key_path(tmp_path).write_bytes(vault.KEY_MAGIC_V2 + b"[] garbage")
    report = vault_service.status_report(tmp_path, tmp_path / "index.db", False)
    assert report["mode"] == "passphrase"
    assert report["kdf"] is None

def test_portable_key_must_be_authenticated_ciphertext_not_legacy_plaintext(tmp_path, monkeypatch):
    # Vault.open_bytes also supports legacy plaintext data rows. A vault.key
    # itself is never such a row; accepting 32 raw bytes here ignores the
    # claimed passphrase and format's authenticated wrapper.
    portable_file(tmp_path, "scrypt", vault.SCRYPT_PARAMS, payload=b"X" * vault.KEY_LEN)
    monkeypatch.setattr(vault, "_derive", lambda *_: b"Y" * vault.KEY_LEN)
    try:
        with pytest.raises(vault.VaultError):
            vault.load(tmp_path, "any wrong passphrase")
    finally:
        vault.install(None)
