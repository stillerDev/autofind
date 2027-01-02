from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from core import api, nameindex
from core import deferred_prewarm as d
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.server_lifetime import ServerLifetime
from core.store import Store


def test_hidden_request_requires_actual_parent_and_window(tmp_path, monkeypatch):
    (tmp_path/"shell.pid").write_text("123", encoding="ascii")
    monkeypatch.setattr(d.sys, "platform", "win32")
    monkeypatch.setattr(d.os, "getppid", lambda: 123)
    monkeypatch.setenv("AUTOFIND_DEFER_HIDDEN_PREWARM", "1")
    monkeypatch.setenv("AUTOFIND_LAZY_WEBVIEW", "1")
    with patch.object(d, "_hidden_native_window", return_value=True) as window:
        assert d.requested(tmp_path, False)
        window.assert_called_once_with(123)
        assert not d.requested(tmp_path, True)
        monkeypatch.setattr(d.os, "getppid", lambda: 999)
        assert not d.requested(tmp_path, False)
    monkeypatch.setattr(d.os, "getppid", lambda: 123)
    with patch.object(d, "_hidden_native_window", return_value=False):
        assert not d.requested(tmp_path, False)
    monkeypatch.delenv("AUTOFIND_LAZY_WEBVIEW")
    with patch.object(d, "_hidden_native_window", side_effect=AssertionError("not a native lazy boot")):
        assert not d.requested(tmp_path, False)


def test_tiny_rankers_eligible_but_invalid_large_name_sidecar_is_not(tmp_path, monkeypatch):
    nameindex.NAME_CACHE.clear()
    e = HashingEmbedder()
    db = tmp_path/"index.db"
    try:
        with Store(db, e.name, e.dim, ram_bm25=False) as store:
            store.upsert_file(str(tmp_path/"hello.txt"), 12, 1, "sha", "text")
            store.commit()
        with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as reader:
            assert d.prove_reopenable(reader) is not None
            monkeypatch.setattr(d, "TINY_NAMES", 0)
            assert d.prove_reopenable(reader) is None
            nameindex._build(reader)
            assert d.prove_reopenable(reader) is not None
            assert nameindex.NAME_CACHE._index is None
            nameindex.sidecar_path(reader).write_bytes(b"bad")
            assert d.prove_reopenable(reader) is None
    finally:
        nameindex.NAME_CACHE.clear()


def test_bm25_cold_or_sealed_corpus_keeps_legacy_startup(tmp_path, monkeypatch):
    from core import store as storemod
    e = HashingEmbedder()
    db = tmp_path/"index.db"
    with Store(db, e.name, e.dim) as store:
        fid = store.upsert_file(str(tmp_path/"x.txt"), 10, 1, "sha", "text")
        text = "hello report foo"
        store.replace_chunks(fid, text, [(0, len(text))], e.encode_passages([text]), fresh=True)
        store.commit()
        monkeypatch.setattr(storemod, "INRAM_BM25_MIN_CHUNKS", 1)
        assert d.prove_reopenable(store) is None
        with patch.object(store, "_load_bm25_memmap", return_value=object()):
            assert d.prove_reopenable(store) is not None
        with patch.object(nameindex, "_can_persist_sidecar", return_value=False):
            assert d.prove_reopenable(store) is None


def sample_snapshot():
    return d.Snapshot((2, 1), (12, 3, 5), (1, 2000, 2999, 2), 3000)


def test_exactly_once_activation_for_concurrent_real_queries(monkeypatch):
    proof = sample_snapshot()
    policy = d.DeferredWarm()
    policy.finish_startup(proof)
    state = SimpleNamespace(reader=object(), job=SimpleNamespace(running=False))
    lock = threading.Lock()
    calls = []
    def prime(reader):
        with lock:
            calls.append(reader)
    monkeypatch.setattr(d, "snapshot", lambda _: proof)
    monkeypatch.setattr(d, "prove_reopenable", lambda _: proof)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: policy.activate(state, lambda: False, prime), range(32)))
    assert calls == [state.reader]
    assert policy.status == "primed-on-demand"


@pytest.mark.parametrize("reason", ["changed", "badsidecar", "indexing", "sealed", "shutdown"])
def test_invalidated_or_busy_proof_never_primes_in_real_query(reason, monkeypatch):
    proof = sample_snapshot()
    policy = d.DeferredWarm()
    policy.finish_startup(proof)
    state = SimpleNamespace(reader=None if reason == "sealed" else object(),
                            job=SimpleNamespace(running=reason == "indexing"))
    monkeypatch.setattr(d, "snapshot", lambda _: None if reason == "changed" else proof)
    monkeypatch.setattr(d, "prove_reopenable", lambda _: None if reason == "badsidecar" else proof)
    warm = Mock()
    policy.activate(state, lambda: reason == "shutdown", warm)
    warm.assert_not_called()
    assert policy.status == "on-demand"
    assert policy.pending is None


@pytest.mark.parametrize("eligible", [True, False])
def test_required_store_readiness_and_backfill_unmodified(tmp_path, monkeypatch, eligible):
    config = IndexConfig(home=tmp_path)
    e = HashingEmbedder()
    with Store(config.db_path, e.name, e.dim) as store:
        store.commit()
    state = api._new_state(tmp_path)
    state.deferred_warm = d.DeferredWarm()
    monkeypatch.setattr(api, "STATE", state)
    monkeypatch.setattr(api, "get_embedder", lambda *_: e)
    monkeypatch.setattr(d, "prove_reopenable", lambda _: sample_snapshot() if eligible else None)
    with patch.object(api, "_warm_rank_caches") as warm, patch.object(api, "_backfill_symbols") as backfill:
        try:
            api._prewarm_index(config.db_path, config)
            assert state.reader is not None and state.ready["ready"]
            assert state.deferred_warm.startup_done.is_set()
            backfill.assert_called_once_with(config.db_path, config)
            if eligible:
                assert state.ready["warm_ms"] is None
                assert state.deferred_warm.status == "deferred"
                warm.assert_not_called()
            else:
                assert state.ready["warm_ms"] is not None
                warm.assert_called_once_with(state.reader)
        finally:
            if state.reader is not None:
                state.reader.close()


@pytest.mark.parametrize("eligible", [True, False])
def test_speculative_queries_only_suppressed_for_accepted_policy(tmp_path, monkeypatch, eligible):
    state = api._new_state(tmp_path)
    state.deferred_warm = d.DeferredWarm()
    state.deferred_warm.finish_startup(sample_snapshot() if eligible else None)
    state.ready["ready"] = True
    monkeypatch.setattr(api, "STATE", state)
    monkeypatch.setattr(api, "PREWARM_QUERY_CACHE_DELAY_S", 0)
    life = ServerLifetime()
    with patch.object(api, "_prewarm_query_cache") as warm:
        api._prewarm_query_cache_after_ready(1234, life)
        if eligible:
            warm.assert_not_called()
        else:
            warm.assert_called_once_with(1234, life)


def test_mcp_demand_callback_only_real_rank_search(tmp_path):
    from core.mcp import McpServer
    e = HashingEmbedder()
    config = IndexConfig(home=tmp_path)
    with Store(config.db_path, e.name, e.dim) as store:
        fid = store.upsert_file(str(tmp_path/"finance.txt"), 15, 1, "sha", "text")
        text = "finance invoice"
        store.replace_chunks(fid, text, [(0, len(text))], e.encode_passages([text]), fresh=True)
        store.commit()
    demand = Mock()
    mcp = McpServer(config.db_path, config, before_search=demand)
    try:
        assert mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        mcp._search({"query": ""})
        demand.assert_not_called()
        assert mcp._search({"query": "finance"})
        demand.assert_called_once()
        assert mcp._answer({"query": "invoice"})
        assert demand.call_count == 2
    finally:
        mcp.close()
        nameindex.NAME_CACHE.clear()


def test_prewarmer_releases_vector_checkout_on_failure():
    store = Mock(vector_backend="pack", dim=384)
    store.pack.side_effect = RuntimeError("interrupted")
    with pytest.raises(RuntimeError):
        api._warm_rank_caches(store)
    store.release_pack.assert_called_once()
