"""CLI vault transitions must own the same profile lease as UI retirement."""
from __future__ import annotations

import argparse

import pytest

from core import applock, cli, vault
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


@pytest.fixture
def profile(tmp_path):
    cfg = IndexConfig(home=tmp_path / "home")
    cfg.ensure_home()
    embedder = HashingEmbedder()
    with Store(cfg.db_path, embedder.name, embedder.dim) as store:
        store.set_meta("sealed", "0")
    return cfg


@pytest.mark.parametrize("action", ["on", "off"])
def test_locked_profile_refuses_cli_seal_before_touching_key(profile, monkeypatch, capsys, action):
    def forbidden(*args, **kwargs):
        pytest.fail("vault mutation reached while profile is serving")

    monkeypatch.setattr(vault, "enable", forbidden)
    monkeypatch.setattr(vault, "load", forbidden)
    handle = applock.try_acquire(profile.home)
    assert handle is not None
    try:
        assert cli._cmd_seal(argparse.Namespace(action=action), profile, profile.db_path) == 1
        assert "close AutoFind" in capsys.readouterr().err
        assert not vault.key_path(profile.home).exists()
        assert cli._cmd_seal(argparse.Namespace(action="status"), profile, profile.db_path) == 0
        assert "sealed" in capsys.readouterr().out
        assert applock.is_running(profile.home)
    finally:
        applock.release(handle)


def test_locked_profile_refuses_cli_passphrase_without_key_creation(profile, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("passphrase mutation reached while profile is serving")

    monkeypatch.setattr(vault, "enable_passphrase", forbidden)
    handle = applock.try_acquire(profile.home)
    assert handle is not None
    try:
        args = argparse.Namespace(action="passphrase", passphrase="synthetic test passphrase")
        assert cli._cmd_vault(args, profile) == 1
        assert "close AutoFind" in capsys.readouterr().err
        assert not vault.key_path(profile.home).exists()
        # Read-only status remains available, even when the key is not configured.
        assert cli._cmd_vault(argparse.Namespace(action="status", json=True), profile) == 1
        assert '"present": false' in capsys.readouterr().out
        assert applock.is_running(profile.home)
    finally:
        applock.release(handle)


@pytest.mark.parametrize("action", ["on", "off"])
def test_cli_seal_lock_covers_vault_and_store_close_on_failure(profile, monkeypatch, action):
    def checked_vault(*args, **kwargs):
        assert applock.is_running(profile.home)

    monkeypatch.setattr(vault, "enable", checked_vault)
    monkeypatch.setattr(vault, "load", checked_vault)
    calls = []

    class FailingStore:
        def __init__(self, *args, **kwargs):
            assert applock.is_running(profile.home)
            calls.append("open")

        def seal_index(self):
            assert applock.is_running(profile.home)
            raise RuntimeError("synthetic seal error")

        unseal_index = seal_index

        def close(self):
            assert applock.is_running(profile.home)
            calls.append("close")

    import core.store
    monkeypatch.setattr(core.store, "Store", FailingStore)
    with pytest.raises(RuntimeError, match="synthetic seal error"):
        cli._cmd_seal(argparse.Namespace(action=action), profile, profile.db_path)
    assert calls == ["open", "close"]
    assert not applock.is_running(profile.home)


def test_cli_passphrase_lock_released_after_exception(profile, monkeypatch):
    def fail(*args, **kwargs):
        assert applock.is_running(profile.home)
        raise vault.VaultError("synthetic key error")

    monkeypatch.setattr(vault, "enable_passphrase", fail)
    args = argparse.Namespace(action="passphrase", passphrase="synthetic test passphrase")
    assert cli._cmd_vault(args, profile) == 1
    assert not applock.is_running(profile.home)
