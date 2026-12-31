import json
import sqlite3
import threading
import urllib.request

import pytest

from core import api, vault
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


def test_verified_result_generation_shares_cache_and_preserves_history(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
    if not hasattr(Store, "generation_token"):
        pytest.skip("optional generation-clock code not installed")
    cfg = IndexConfig(home=tmp_path / "home")
    cfg.ensure_home()
    e = HashingEmbedder()
    with Store(cfg.db_path, e.name, e.dim) as s:
        for word in ("invoice", "report"):
            fid = s.upsert_file(str(tmp_path / f"{word}.txt"), 15, 1, word, "text")
            s.replace_chunks(fid, word + " synthetic token")
    with (
        Store(cfg.db_path, e.name, e.dim, readonly=True) as a,
        Store(cfg.db_path, e.name, e.dim, readonly=True) as b,
    ):
        x = api._response_cache_stamp(a)
        assert x is not None and x[0] == "result-clock" and api._response_cache_stamp(b) == x
    server, base = api.start_server(cfg.db_path, cfg, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    calls = []
    original = api.Handler._run_search

    def counted(self, *args, **kwargs):
        calls.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(api.Handler, "_run_search", counted)

    def get(path):
        with urllib.request.urlopen(base + path, timeout=10) as r:
            return json.loads(r.read())

    try:
        a = get("api/search?q=invoice")
        get("api/search?q=report")
        b = get("api/search?q=invoice")
        assert a == b and len(calls) == 2
        assert get("api/stats")["recent_searches"][0]["q"] == "invoice"
        with Store(cfg.db_path, e.name, e.dim) as writer:
            fid = writer.upsert_file(str(tmp_path / "invoice-extra.txt"), 15, 1, "extra", "text")
            writer.replace_chunks(fid, "invoice another synthetic token")
        c = get("api/search?q=invoice")
        assert len(calls) == 3 and c["total"] > b["total"]
        # External trigger removal must fail closed instead of serving a
        # result-clock key no longer protected by all required SQL triggers.
        conn = sqlite3.connect(cfg.db_path)
        try:
            conn.execute("DROP TRIGGER af_gen1_file_rows_update")
            conn.commit()
        finally:
            conn.close()
        get("api/search?q=invoice")
        assert len(calls) == 4
        vault.install(vault.Vault(b"V" * 32))
        with Store(cfg.db_path, e.name, e.dim, readonly=True) as r:
            assert api._response_cache_stamp(r) is None
    finally:
        server.server_close()
        thread.join(5)
        vault.install(None)


def test_legacy_repeated_hit_does_not_open_optional_history_writer(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")
    cfg = IndexConfig(home=tmp_path / "home")
    cfg.ensure_home()
    e = HashingEmbedder()
    with Store(cfg.db_path, e.name, e.dim) as s:
        fid = s.upsert_file(str(tmp_path / "invoice.txt"), 15, 1, "data", "text")
        s.replace_chunks(fid, "invoice synthetic token")
    server, base = api.start_server(cfg.db_path, cfg, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    calls = []
    original = api.Handler._save_recent_query

    def counted(self, *args, **kwargs):
        calls.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(api.Handler, "_save_recent_query", counted)
    try:
        for _ in range(2):
            with urllib.request.urlopen(base + "api/search?q=invoice", timeout=10) as r:
                r.read()
        assert len(calls) == 1
    finally:
        server.server_close()
        thread.join(5)
