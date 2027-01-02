"""Speculative warm-up must yield to real initial indexing."""
import io
import json
from types import SimpleNamespace
from urllib.parse import urlparse

from core import api


def test_empty_index_avoids_speculative_searches(monkeypatch):
    calls = []
    monkeypatch.setattr(api, "STATE", SimpleNamespace(job=SimpleNamespace(running=False)))
    def request(url, **kwargs):
        calls.append(urlparse(url).path)
        return io.BytesIO(json.dumps({"files": 0, "recent_searches": []}).encode())
    monkeypatch.setattr("urllib.request.urlopen", request)
    monkeypatch.setattr(api, "_default_roots", lambda: ["synthetic-only"])
    api._prewarm_query_cache(1)
    assert calls == ["/api/stats"]


def test_active_index_preempts_before_and_during_warmup(monkeypatch):
    calls = []
    job = SimpleNamespace(running=True)
    monkeypatch.setattr(api, "STATE", SimpleNamespace(job=job))
    monkeypatch.setattr(api, "_default_roots", lambda: ["synthetic-only"])
    def request(url, **kwargs):
        calls.append(urlparse(url).path)
        if calls[-1] == "/api/search":
            job.running = True
        return io.BytesIO(json.dumps({"files": 12, "recent_searches": []}).encode())
    monkeypatch.setattr("urllib.request.urlopen", request)
    api._prewarm_query_cache(1)
    assert calls == []
    job.running = False
    api._prewarm_query_cache(1)
    assert calls == ["/api/stats", "/api/search"]


def test_nonempty_quiet_index_retains_warmup(monkeypatch):
    calls = []
    monkeypatch.setattr(api, "STATE", SimpleNamespace(job=SimpleNamespace(running=False)))
    monkeypatch.setattr(api, "_default_roots", lambda: ["synthetic-only"])
    def request(url, **kwargs):
        calls.append(urlparse(url).path)
        return io.BytesIO(json.dumps({"files": 12, "recent_searches": [{"q": "unique fixture"}]}).encode())
    monkeypatch.setattr("urllib.request.urlopen", request)
    api._prewarm_query_cache(1)
    assert calls == ["/api/stats"] + ["/api/search"] * (len(api.PREWARM_COMMON_QUERIES) + 2)
