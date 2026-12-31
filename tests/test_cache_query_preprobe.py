"""A cache-miss shortcut must not bypass validation of any possible hit."""
import json
import threading
import urllib.parse
import urllib.request
from unittest.mock import patch

from core import api
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


def test_new_query_skips_only_impossible_cache_probe(tmp_path, monkeypatch):
    cfg = IndexConfig(home=tmp_path / "home")
    cfg.ensure_home()
    e = HashingEmbedder()
    with Store(cfg.db_path, e.name, e.dim, ram_bm25=False) as w:
        for i in range(8):
            fid = w.upsert_file(str(tmp_path / f"invoice{i}.txt"), 100, i, f"h{i}", "text")
            w.replace_chunks(fid, "invoice report")
        w.commit()
    server, base = api.start_server(cfg.db_path, cfg, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    original = api._response_cache_stamp
    probes = []

    def stamp(store):
        probes.append(1)
        return original(store)

    def get(q):
        url = base + "api/search?" + urllib.parse.urlencode({"q": q, "warmup": 1})
        with urllib.request.urlopen(url, timeout=10) as res:
            return json.load(res)

    try:
        # Warmup=1 suppresses history writes and makes a same-key hit repeatable.
        with patch.object(api, "_response_cache_stamp", stamp):
            get("invoice")
            assert len(probes) == 2  # compute before+after
            before = len(probes)
            second = get("report")
            assert len(probes) - before == 2  # distinct key: no extra probe
            before = len(probes)
            assert get("report") == second
            assert len(probes) - before == 1  # real hit still verifies stamp
            with Store(cfg.db_path, e.name, e.dim) as w:
                fid = w.upsert_file(str(tmp_path / "external.txt"), 100, 99, "external", "text")
                w.replace_chunks(fid, "report")
                w.commit()
            before = len(probes)
            after = get("report")
            assert after["total"] > second["total"]
            assert len(probes) - before == 3  # previously cached query, now stale
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=8)


def test_cache_query_suffix_requires_exact_delimiter():
    with api.STATE.search_lock:
        original = api.STATE.search_cache
        try:
            api.STATE.search_cache = {
                api._response_cache_key('{"q":["invoice"]}', ("stamp", 1)): b"1",
                api._response_cache_key('compare:{"q":["invoice"]}', ("stamp", 2)): b"2",
            }
            assert api._cache_may_contain_query('{"q":["invoice"]}')
            assert api._cache_may_contain_query('compare:{"q":["invoice"]}')
            assert not api._cache_may_contain_query('{"q":["report"]}')
            assert not api._cache_may_contain_query('invoice"]}')
        finally:
            api.STATE.search_cache = original
