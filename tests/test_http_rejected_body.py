"""Early POST rejection must close cleanly without dispatching unread bytes."""
import http.client
import json
import socket
import threading
import time

import pytest

from core import api
from core.config import IndexConfig


@pytest.fixture
def listener(tmp_path):
    cfg = IndexConfig(home=tmp_path / "home")
    cfg.ensure_home()
    server, _ = api.start_server(cfg.db_path, cfg, port=0)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


@pytest.mark.parametrize("kind,status", [("type", 415), ("token", 403), ("host", 403)])
def test_split_small_rejected_body_drains_before_socket_close(listener, monkeypatch, kind, status):
    # The split is deliberate, not a latency benchmark. Give the fixture
    # extra scheduling headroom under full-suite contention; the bounded
    # missing-body test below exercises the actual production deadline.
    monkeypatch.setattr(api, "REJECT_DRAIN_SECONDS", .5)
    rejected, finished = threading.Event(), threading.Event()
    host_ok, finish = api.Handler._host_ok, api.Handler.finish

    def observe(handler):
        allowed = host_ok(handler)
        if handler.command == "POST":
            rejected.set()
        return allowed

    def on_finish(handler):
        try:
            finish(handler)
        finally:
            finished.set()

    monkeypatch.setattr(api.Handler, "_host_ok", observe)
    monkeypatch.setattr(api.Handler, "finish", on_finish)
    host = f"127.0.0.1:{listener}"
    headers = [
        "POST /api/index/cancel HTTP/1.1", "Host: " + ("invalid.local" if kind == "host" else host),
        "Content-Length: 2", "Connection: close",
        "Content-Type: " + ("text/plain" if kind == "type" else "application/json"),
    ]
    if kind == "token":
        headers.append(f"Origin: http://{host}")
    with socket.create_connection(("127.0.0.1", listener), timeout=2) as conn:
        conn.sendall(("\r\n".join(headers) + "\r\n\r\n").encode())
        assert rejected.wait(2)
        # A recognized bounded frame must remain open long enough to discard
        # its separately delivered body. Returning immediately could reset the
        # response on Windows when the remaining two bytes arrive.
        assert not finished.wait(.02)
        conn.sendall(b"{}")
        response = http.client.HTTPResponse(conn)
        response.begin()
        assert response.status == status
        assert response.getheader("Connection") == "close"
        assert "error" in json.loads(response.read())
        response.close()
        assert finished.wait(2)


def test_bad_host_does_not_dispatch_http_shaped_body(listener):
    # This is data for the refused POST, not an independent pipelined GET.
    body = f"GET /api/progress HTTP/1.1\r\nHost: 127.0.0.1:{listener}\r\nConnection: close\r\n\r\n".encode()
    message = (
        "POST /api/index/cancel HTTP/1.1\r\nHost: invalid.local\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
    ).encode() + body
    with socket.create_connection(("127.0.0.1", listener), timeout=2) as conn:
        conn.sendall(message)
        wire = bytearray()
        while chunk := conn.recv(4096):
            wire.extend(chunk)
    assert wire.startswith(b"HTTP/1.1 403")
    assert wire.count(b"HTTP/1.1 ") == 1
    assert b"Connection: close" in wire


def test_rejected_post_missing_body_is_bounded(listener):
    with socket.create_connection(("127.0.0.1", listener), timeout=1) as conn:
        start = time.monotonic()
        conn.sendall((
            f"POST /api/focus HTTP/1.1\r\nHost: 127.0.0.1:{listener}\r\n"
            "Content-Type: text/plain\r\nContent-Length: 4096\r\n\r\n"
        ).encode())
        response = http.client.HTTPResponse(conn)
        response.begin()
        assert response.status == 415
        assert "error" in json.loads(response.read())
        assert time.monotonic() - start < 1
        response.close()


@pytest.mark.parametrize("header,status", [
    ("Content-Length: 999999999", 413),
    ("Content-Length: bogus", 400),
    ("Content-Length: 0\r\nContent-Length: 2", 400),
    ("Transfer-Encoding: chunked", 400),
])
def test_unbounded_or_ambiguous_frames_never_read(listener, header, status):
    with socket.create_connection(("127.0.0.1", listener), timeout=1) as conn:
        conn.sendall((
            f"POST /api/index HTTP/1.1\r\nHost: 127.0.0.1:{listener}\r\n"
            f"Content-Type: application/json\r\n{header}\r\n\r\n"
        ).encode())
        response = http.client.HTTPResponse(conn)
        response.begin()
        assert response.status == status
        assert response.getheader("Connection") == "close"
        assert "error" in json.loads(response.read())
        response.close()


def test_incomplete_json_body_is_not_dispatched(listener, monkeypatch):
    called = []
    monkeypatch.setattr(api.Handler, "focus_hook", lambda: called.append(True))
    with socket.create_connection(("127.0.0.1", listener), timeout=1) as conn:
        conn.sendall((
            f"POST /api/focus HTTP/1.1\r\nHost: 127.0.0.1:{listener}\r\n"
            "Content-Type: application/json\r\nContent-Length: 8\r\n\r\n{}"
        ).encode())
        conn.shutdown(socket.SHUT_WR)
        response = http.client.HTTPResponse(conn)
        response.begin()
        assert response.status == 400
        assert response.getheader("Connection") == "close"
        assert json.loads(response.read()) == {"error": "incomplete request body"}
        assert not called
        response.close()


def test_malformed_target_rejects_small_body(listener):
    with socket.create_connection(("127.0.0.1", listener), timeout=1) as conn:
        conn.sendall((
            f"POST http://[broken/api/focus HTTP/1.1\r\nHost: 127.0.0.1:{listener}\r\n"
            "Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
        ).encode())
        response = http.client.HTTPResponse(conn)
        response.begin()
        assert response.status == 400
        assert response.getheader("Connection") == "close"
        assert json.loads(response.read()) == {"error": "invalid request target"}
        response.close()


def test_expect_continue_rejected_body_does_not_deadlock(listener, monkeypatch):
    monkeypatch.setattr(api, "REJECT_DRAIN_SECONDS", .5)
    with socket.create_connection(("127.0.0.1", listener), timeout=1) as conn:
        conn.sendall((
            f"POST /api/focus HTTP/1.1\r\nHost: 127.0.0.1:{listener}\r\n"
            "Content-Type: text/plain\r\nContent-Length: 2\r\nExpect: 100-continue\r\n\r\n"
        ).encode())
        interim = bytearray()
        while not interim.endswith(b"\r\n\r\n"):
            chunk = conn.recv(1)
            assert chunk
            interim.extend(chunk)
        assert interim.startswith(b"HTTP/1.1 100")
        conn.sendall(b"{}")
        response = http.client.HTTPResponse(conn)
        response.begin()
        assert response.status == 415
        assert response.getheader("Connection") == "close"
        assert "error" in json.loads(response.read())
        response.close()
