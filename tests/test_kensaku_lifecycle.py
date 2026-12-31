"""Regression tests for the loopback companion bridge."""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core import kensaku_compare as bridge


class Process:
    def __init__(self):
        self.dead = False

    def poll(self):
        return 0 if self.dead else None

    def terminate(self):
        self.dead = True

    def kill(self):
        self.dead = True

    def wait(self, timeout=None):
        return 0


def fake_install(tmp_path, monkeypatch):
    (tmp_path / "http.token").write_text("first-token", encoding="utf-8")
    monkeypatch.setattr(bridge, "_cli_candidates", lambda: [tmp_path / "kensaku-cli"])
    monkeypatch.setattr(bridge, "_find_data_dir", lambda: tmp_path)
    ports = iter([41001, 41002])
    monkeypatch.setattr(bridge, "_free_loopback_port", lambda: next(ports))
    processes = []

    def launch(*args, **kwargs):
        process = Process()
        processes.append(process)
        return process

    monkeypatch.setattr(bridge.subprocess, "Popen", launch)
    return processes


@pytest.mark.parametrize("old_health", [True, False])
def test_cancelled_start_never_owns_replacement(tmp_path, monkeypatch, old_health):
    processes = fake_install(tmp_path, monkeypatch)
    comp = bridge.KensakuComparison()
    entered = threading.Event()
    release = threading.Event()
    errors = []

    def health(*args):
        if threading.current_thread().name == "old-start":
            entered.set()
            assert release.wait(5)
            return old_health
        return True

    monkeypatch.setattr(comp, "_health", health)

    def start_old():
        try:
            comp.start()
        except bridge.KensakuCompareError as exc:
            errors.append(exc.code)

    first = threading.Thread(target=start_old, name="old-start")
    first.start()
    try:
        assert entered.wait(5)
        assert comp.stop()["running"] is False
        (tmp_path / "http.token").write_text("replacement-token", encoding="utf-8")
        assert comp.start()["running"] is True
        assert comp._process is processes[1]
    finally:
        release.set()
        first.join(5)
    assert not first.is_alive()
    assert errors == ["start_failed"]
    assert comp._process is processes[1] and processes[1].poll() is None
    assert comp._token == "replacement-token"
    comp.stop()


def test_starting_child_is_not_running_until_health_and_token(tmp_path, monkeypatch):
    fake_install(tmp_path, monkeypatch)
    comp = bridge.KensakuComparison()
    entered = threading.Event()
    release = threading.Event()

    def health(*args):
        entered.set()
        return release.wait(5)

    monkeypatch.setattr(comp, "_health", health)
    first = threading.Thread(target=comp.start)
    first.start()
    try:
        assert entered.wait(5)
        assert comp.status()["running"] is False
        with pytest.raises(bridge.KensakuCompareError, match="start_in_progress"):
            comp.start()
    finally:
        release.set()
        first.join(5)
    assert comp.status()["running"] is True
    comp.stop()


@contextmanager
def local_server(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def handler_for(response):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, headers, body = response(self)
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    return Handler


def connected_comp(url):
    comp = bridge.KensakuComparison()
    comp._process = Process()
    comp._base_url = url
    comp._token = "synthetic-token"
    return comp


def test_search_does_not_follow_redirect_or_send_token_to_other_listener():
    seen = []

    def target(request):
        seen.append((request.path, request.headers.get("Authorization")))
        return 200, {}, b'{"results":[],"total":0}'

    with local_server(handler_for(target)) as target_url:
        def redirect(_):
            return 302, {"Location": target_url + "/elsewhere"}, b""
        with local_server(handler_for(redirect)) as origin:
            with pytest.raises(bridge.KensakuCompareError, match="search_failed"):
                connected_comp(origin).search("synthetic-query")
    assert seen == []


def test_search_rejects_oversized_and_malformed_companion_payload(monkeypatch):
    payload = json.dumps({"results": [], "total": 0, "padding": "x" * 1000}).encode()
    monkeypatch.setattr(bridge, "MAX_SEARCH_RESPONSE_BYTES", 100, raising=False)
    with local_server(handler_for(lambda _: (200, {}, payload))) as url:
        with pytest.raises(bridge.KensakuCompareError, match="search_failed"):
            connected_comp(url).search("synthetic-query")

    payload = b'{"results":[],"total":[]}'
    with local_server(handler_for(lambda _: (200, {}, payload))) as url:
        with pytest.raises(bridge.KensakuCompareError, match="search_failed"):
            connected_comp(url).search("synthetic-query")

def test_loopback_search_ignores_environment_proxy(monkeypatch):
    proxy_seen = []
    target_seen = []

    def proxy(request):
        proxy_seen.append(request.path)
        return 200, {}, b'{"results":[],"total":99}'

    def target(request):
        target_seen.append(request.headers.get("Authorization"))
        return 200, {}, b'{"results":[{"name":"synthetic"}],"total":1}'

    with local_server(handler_for(proxy)) as proxy_url:
        for variable in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY"):
            monkeypatch.setenv(variable, proxy_url)
        monkeypatch.setenv("no_proxy", "")
        monkeypatch.setenv("NO_PROXY", "")
        with local_server(handler_for(target)) as url:
            assert connected_comp(url).search("synthetic-query")["total"] == 1
    assert proxy_seen == []
    assert target_seen == ["Bearer synthetic-token"]


def test_invalid_or_oversized_token_is_not_used(tmp_path):
    p = tmp_path / "http.token"
    for content in (b"\xff", b"first\nsecond", b"x" * (bridge.MAX_TOKEN_BYTES + 1)):
        p.write_bytes(content)
        assert bridge._read_token(p) == ""
    p.write_bytes(b"synthetic-token\n")
    assert bridge._read_token(p) == "synthetic-token"


def test_server_retirement_releases_only_owned_companion(tmp_path, monkeypatch):
    from core import api
    from core.config import IndexConfig
    from core.embed import HashingEmbedder
    from core.store import Store

    cfg = IndexConfig(home=tmp_path / "af")
    cfg.ensure_home()
    embedder = HashingEmbedder()
    with Store(cfg.db_path, embedder.name, embedder.dim):
        pass
    comp = connected_comp("http://127.0.0.1:41001")
    process = comp._process
    monkeypatch.setattr(bridge, "COMPARISON", comp)
    server, _ = api.start_server(cfg.db_path, cfg, port=0)
    server.server_close()
    assert server.lifetime.closed.is_set()
    assert comp._process is None and process.poll() is not None
