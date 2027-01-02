"""Seal/unseal mode and its FTS visibility must switch as one transaction."""
import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request, urlopen

import pytest

from core import api, bm25, vault
from core import store as storage
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


@pytest.fixture
def profile(tmp_path, monkeypatch):
    cfg = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    cfg.ensure_home()
    embed = HashingEmbedder()
    with Store(cfg.db_path, embed.name, embed.dim) as store:
        fid = store.upsert_file(str(tmp_path / "private.txt"), 80, 1, "ab" * 32, "text")
        store.replace_chunks(fid, "syntheticsecrettoken only exists in this isolated index")
        store.commit()
    passphrase = "synthetic-only-passphrase"
    monkeypatch.setenv(vault.PASSPHRASE_ENV, passphrase)
    vault.enable_passphrase(cfg.home, passphrase)
    session = SimpleNamespace(config=cfg, base="", server=None, thread=None,
                              key_bytes=vault.key_path(cfg.home).read_bytes())

    def start():
        session.server, session.base = api.start_server(cfg.db_path, cfg, port=0)
        session.thread = threading.Thread(target=session.server.serve_forever)
        session.thread.start()
        assert vault.current_for(cfg.home) is not None

    def close():
        if session.server is not None:
            session.server.shutdown()
            session.server.server_close()
            session.thread.join(5)
            session.server = None
        assert vault.current() is None

    def restart():
        close()
        start()

    session.restart = restart
    try:
        start()
        yield session
    finally:
        close()


def switch(base, action):
    req = Request(base + "api/seal", data=json.dumps({"action": action}).encode(),
                  headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=3) as response:
        assert response.status == 202
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with urlopen(base + "api/seal", timeout=3) as response:
            result = json.load(response)
        if not result["working"]:
            return result
        time.sleep(.02)
    pytest.fail("seal worker did not retire")


def persisted(db):
    conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        flag = conn.execute("SELECT value FROM meta WHERE key='sealed'").fetchone()
        encrypted = vault.Vault.is_sealed(conn.execute("SELECT data FROM file_texts").fetchone()[0])
        fts = conn.execute("SELECT 1 FROM sqlite_master WHERE name='chunks_fts'").fetchone()
        hits = conn.execute(
            "SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH 'syntheticsecrettoken'"
        ).fetchone()[0] if fts else None
        return bool(flag and flag[0] == "1"), encrypted, fts is not None, hits
    finally:
        conn.close()


def deny_fts_transition(monkeypatch, method, operation, *, name="chunks_fts"):
    original = getattr(Store, method)

    def interrupted(store, *args, **kwargs):
        def authorize(code, arg1, *_):
            if code == operation and (name is None or arg1 == name):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        store.conn.set_authorizer(authorize)
        try:
            return original(store, *args, **kwargs)
        finally:
            store.conn.set_authorizer(None)

    monkeypatch.setattr(Store, method, interrupted)


@pytest.mark.parametrize("bounded", ["0", "1"])
def test_failed_seal_fts_drop_preserves_previous_mode_and_retries(profile, monkeypatch, bounded):
    cfg, base = profile.config, profile.base
    monkeypatch.setenv("AUTOFIND_BOUNDED_VAULT_MAINTENANCE", bounded)
    assert persisted(cfg.db_path) == (False, False, True, 1)
    with monkeypatch.context() as fault:
        deny_fts_transition(fault, "seal_index", sqlite3.SQLITE_DROP_VTABLE)
        failed = switch(base, "on")
    assert failed["error"] and "authoriz" in failed["error"].lower()
    assert (failed["sealed"], persisted(cfg.db_path)) == (False, (False, False, True, 1))
    assert vault.current_for(cfg.home) is not None
    assert vault.key_path(cfg.home).read_bytes() == profile.key_bytes
    assert not storage._BLOCK_CACHE and not storage._DATA_CACHE
    if bounded == "1":
        profile.restart()
        base = profile.base
        assert persisted(cfg.db_path) == (False, False, True, 1)
    result = switch(base, "on")
    assert result["sealed"] and result["error"] is None
    assert persisted(cfg.db_path) == (True, True, False, None)
    assert Path(str(cfg.db_path) + ".bm25seal").read_bytes().startswith(bm25.SEG_MAGIC)
    assert not list(cfg.home.glob(cfg.db_path.name + ".nameidx*"))


@pytest.mark.parametrize("bounded", ["0", "1"])
def test_failed_unseal_fts_rebuild_preserves_encryption_and_retries(profile, monkeypatch, bounded):
    cfg, base = profile.config, profile.base
    monkeypatch.setenv("AUTOFIND_BOUNDED_VAULT_MAINTENANCE", bounded)
    result = switch(base, "on")
    assert result["sealed"] and result["error"] is None
    assert persisted(cfg.db_path) == (True, True, False, None)
    with monkeypatch.context() as fault:
        deny_fts_transition(fault, "unseal_index", sqlite3.SQLITE_CREATE_VTABLE)
        failed = switch(base, "off")
    assert failed["error"] and "authoriz" in failed["error"].lower()
    assert (failed["sealed"], persisted(cfg.db_path)) == (True, (True, True, False, None))
    assert vault.current_for(cfg.home) is not None
    assert vault.key_path(cfg.home).read_bytes() == profile.key_bytes
    assert not storage._BLOCK_CACHE and not storage._DATA_CACHE
    if bounded == "1":
        profile.restart()
        base = profile.base
        assert persisted(cfg.db_path) == (True, True, False, None)
    result = switch(base, "off")
    assert not result["sealed"] and result["error"] is None
    assert persisted(cfg.db_path) == (False, False, True, 1)


def test_strict_name_sidecar_cleanup_failure_precedes_logical_commit(profile, monkeypatch):
    cfg = profile.config
    companion = Path(str(cfg.db_path) + ".nameidx")
    companion.write_bytes(b"synthetic plaintext cache")
    original = Store._evict_name_sidecars
    checks = 0

    def fail_final_precommit_check(store, strict=False):
        nonlocal checks
        checks += 1
        if checks == 2:
            raise OSError("synthetic locked plaintext companion")
        return original(store, strict=strict)

    with monkeypatch.context() as fault:
        fault.setattr(Store, "_evict_name_sidecars", fail_final_precommit_check)
        failed = switch(profile.base, "on")
    assert "locked plaintext companion" in failed["error"]
    assert not failed["sealed"]
    assert persisted(cfg.db_path) == (False, False, True, 1)
    assert not companion.exists()  # reversible cache loss; source rows remain
    assert switch(profile.base, "on")["error"] is None


def test_postcommit_vacuum_failure_reports_actual_mode(profile, monkeypatch):
    with monkeypatch.context() as fault:
        # SQLite implements VACUUM by attaching a temporary DB. Refuse that
        # operation only: the preceding ciphertext+FTS transaction succeeds.
        deny_fts_transition(fault, "seal_index", sqlite3.SQLITE_ATTACH, name=None)
        failed = switch(profile.base, "on")
    assert failed["error"] and failed["sealed"]
    assert persisted(profile.config.db_path) == (True, True, False, None)
    # Retry cleanup from the committed sealed state (not phantom plaintext).
    result = switch(profile.base, "on")
    assert result["sealed"] and result["error"] is None


def test_seal_handles_legacy_vocab_view(profile):
    db = profile.config.db_path
    conn = sqlite3.connect(db)
    try:
        conn.execute("DROP TABLE chunks_vocab")
        conn.execute("CREATE VIEW chunks_vocab AS SELECT 'syntheticsecrettoken' AS term")
        conn.commit()
    finally:
        conn.close()
    result = switch(profile.base, "on")
    assert result["sealed"] and result["error"] is None
    with closing(sqlite3.connect(db)) as reader:
        assert not reader.execute("SELECT 1 FROM sqlite_master WHERE name='chunks_vocab'").fetchone()
    result = switch(profile.base, "off")
    assert not result["sealed"] and result["error"] is None
    assert persisted(db) == (False, False, True, 1)


@pytest.mark.parametrize("bounded", ["0", "1"])
def test_direct_store_pending_postings_and_revision_survive_mode_cycle(tmp_path, monkeypatch, bounded):
    monkeypatch.setenv("AUTOFIND_BOUNDED_VAULT_MAINTENANCE", bounded)
    monkeypatch.setenv("AUTOFIND_BATCH_CONTENT_REVISION", "1")
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
    db = tmp_path / "direct.db"
    embed = HashingEmbedder()
    vault.install(vault.Vault(b"p" * 32))
    try:
        with Store(db, embed.name, embed.dim) as store:
            fid = store.upsert_file(str(tmp_path / "pending.txt"), 20, 1, "ab" * 32, "text")
            text = "pendingvaulttoken from an uncommitted document"
            store.replace_chunks(fid, text)
            assert store.conn.in_transaction and store._pending_fts_rows
            assert store._content_revision_dirty

            # Seal owns the transaction containing the pending content.
            # Old FTS descriptors are unnecessary once its authoritative
            # chunk/text rows have been committed as sealed.
            store.seal_index()
            assert store.sealed and not store._pending_fts_rows
            assert not store.conn.in_transaction and not store._content_revision_dirty
            store.commit()  # must not try to flush postings into dropped FTS
            assert store.conn.execute(
                "SELECT value FROM meta WHERE key='bm25_content_revision'"
            ).fetchone()[0]
            assert store.file_text(fid) == text
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
                assert vault.Vault.is_sealed(reader.execute("SELECT data FROM file_texts").fetchone()[0])
                assert not reader.execute("SELECT 1 FROM sqlite_master WHERE name='chunks_fts'").fetchone()

            # Unseal reconstructs the pending document's postings from its
            # committed spans rather than replaying stale pending descriptors.
            store.unseal_index()
            assert not store.sealed and not store._pending_fts_rows
            store.commit()
            assert not store.conn.in_transaction
            assert store.bm25("pendingvaulttoken", 10)
            assert store.file_text(fid) == text
            assert store.conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == 1
    finally:
        storage.clear_bm25_cache()
        storage.clear_text_caches()
        vault.install(None)
