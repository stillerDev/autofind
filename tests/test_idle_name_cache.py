"""Idle expiry only drops cache ownership; active mmap leases remain valid."""
from __future__ import annotations

import time
from unittest.mock import patch

import numpy as np
import pytest

from core import api, nameindex
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


def test_idle_expiry_reuses_verified_sidecar_and_keeps_caller_reference(tmp_path, monkeypatch):
    monkeypatch.setattr(nameindex, "MMAP_MIN_FILES", 1)
    monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "1")
    e = HashingEmbedder()
    nameindex.NAME_CACHE.clear()
    try:
        with Store(tmp_path / "index.db", e.name, e.dim, ram_bm25=False) as store:
            store.upsert_file(str(tmp_path / "\u0411\u0130.txt"), 128, 1, b"hash", "text")
            store.commit()
            old = nameindex.load(store)
            assert isinstance(old.blob_array, np.memmap)
            expected = old.search("\u0431", 10)
            assert not nameindex.NAME_CACHE.expire_idle_mapped(5)
            nameindex.NAME_CACHE._last_used = time.monotonic() - 10
            assert nameindex.NAME_CACHE.expire_idle_mapped(5)
            assert nameindex.NAME_CACHE._index is None
            assert old.search("\u0431", 10) == expected  # caller's mapping still usable
            with patch.object(nameindex.NameIndex, "from_rows", side_effect=AssertionError("unexpected rebuild")), patch.object(nameindex.NameIndex, "from_row_iter", side_effect=AssertionError("unexpected rebuild")):
                fresh = nameindex.load(store)
            assert fresh is not old and fresh.search("\u0431", 10) == expected
            assert not nameindex.NAME_CACHE.expire_idle_mapped(5)
            del old, fresh
    finally:
        nameindex.NAME_CACHE.clear()


def test_heap_and_sealed_builds_not_expired(tmp_path, monkeypatch):
    nameindex.NAME_CACHE.clear()
    try:
        with Store(tmp_path / "index.db", ram_bm25=False) as store:
            store.upsert_file(str(tmp_path / "public.txt"), 128, 1, b"hash", "text")
            store.commit()
            monkeypatch.setattr(nameindex, "_can_persist_sidecar", lambda _store: False)
            index = nameindex.load(store)
            assert not isinstance(index.blob_array, np.memmap)
            nameindex.NAME_CACHE._last_used = time.monotonic() - 10
            assert not nameindex.NAME_CACHE.expire_idle_mapped(5)
            assert nameindex.NAME_CACHE._index is index
    finally:
        nameindex.NAME_CACHE.clear()


@pytest.mark.parametrize("value,want", [("", 0), ("0", 0), ("-1", 0), ("4", 0), ("5", 5), ("60", 60), ("3601", 0), ("junk", 0)])
def test_idle_setting_bounded(monkeypatch, value, want):
    monkeypatch.setenv("AUTOFIND_NAME_CACHE_IDLE_SECONDS", value)
    assert api._idle_name_cache_seconds() == want


def test_idle_worker_lifetime_and_admission_guards(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_NAME_CACHE_IDLE_SECONDS", "5")
    cfg = IndexConfig(home=tmp_path)
    server, _ = api.start_server(cfg.db_path, cfg, port=0)
    try:
        with patch.object(nameindex.NAME_CACHE, "expire_idle_mapped", return_value=True) as expire:
            with api._index_access() as allowed:
                assert allowed
                assert not api._expire_idle_name_cache(5)
            with api._reserve_seal(require_idle=True) as reserved:
                assert reserved
                assert not api._expire_idle_name_cache(5)
            with patch.object(api.STATE.job, "running", True):
                assert not api._expire_idle_name_cache(5)
            expire.assert_not_called()
            assert api._expire_idle_name_cache(5)
            expire.assert_called_once_with(5)
        assert any(t.name == "autofind-idle-name-cache" for t in server.lifetime._workers)
    finally:
        server.server_close()
    assert server.lifetime.closed.is_set()
    assert not server.lifetime._workers
