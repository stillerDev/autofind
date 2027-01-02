import json
import threading
import urllib.error
import urllib.request
from unittest.mock import patch

import pytest

from core import api, applock, vault
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


def profile(tmp_path, name, count):
    cfg = IndexConfig(home=tmp_path / name)
    cfg.ensure_home()
    e = HashingEmbedder()
    with Store(cfg.db_path, e.name, e.dim) as s:
        for i in range(count):
            fid = s.upsert_file(
                str(tmp_path / name / f"{name}-{i}.txt"), 15, 1, f"{name}{i}", "text"
            )
            s.replace_chunks(fid, f"{name} unique synthetic token")
    return cfg


def request(url, path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        url + path, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as ex:
        return ex.code, json.loads(ex.read())


def start(cfg):
    server, url = api.start_server(cfg.db_path, cfg, port=0)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, url, t


def test_refuses_second_profile_without_mutating_owner(tmp_path):
    a = profile(tmp_path, "profile-alpha", 1)
    b = profile(tmp_path, "profile-beta", 3)
    first, url, t = start(a)
    other = None
    try:
        state = api.STATE
        token = state.session_token
        assert request(url, "api/health")[1]["files"] == 1
        try:
            other, _ = api.start_server(b.db_path, b, port=0)
        except RuntimeError as ex:
            assert "active or retiring" in str(ex)
        else:
            pytest.fail("second listener was granted shared profile state")
        assert api.STATE is state and api.STATE.session_token == token
        assert request(url, "api/health")[1]["files"] == 1
    finally:
        if other is not None:
            other.server_close()
        first.shutdown()
        first.server_close()
        t.join(5)


def test_close_before_serve_and_bind_failure_do_not_poison_next_owner(tmp_path):
    a = profile(tmp_path, "profile-alpha", 1)
    b = profile(tmp_path, "profile-beta", 2)
    first, _ = api.start_server(a.db_path, a, port=0)
    state = api.STATE
    first.server_close()  # never entered serve_forever, must not hang
    assert first.lifetime.closed.is_set()
    with patch.object(api, "ManagedHTTPServer", side_effect=OSError("synthetic bind failure")):
        with pytest.raises(RuntimeError, match="no free port"):
            api.start_server(b.db_path, b, port=0)
    assert api.STATE is state
    second, url, t = start(b)
    try:
        assert api.STATE is not state
        assert request(url, "api/health")[1]["files"] == 2
    finally:
        second.shutdown()
        second.server_close()
        t.join(5)


def test_retirement_keeps_profile_lock_and_refuses_handoff(tmp_path, monkeypatch):
    from core import server_lifetime as life

    a = profile(tmp_path, "profile-alpha", 1)
    b = profile(tmp_path, "profile-beta", 2)
    handle = applock.try_acquire(a.home)
    assert handle is not None
    lease = life.ProfileRelease(lambda: applock.release(handle))
    first, url, t = start(a)
    first.lifetime.adopt(lease)
    (a.home / "app.port").write_text(str(first.server_address[1]))
    entered = threading.Event()
    release = threading.Event()
    replies = []

    def slow_health(handler):
        entered.set()
        assert release.wait(5)
        handler._json({"ok": True})

    monkeypatch.setattr(api.Handler, "_health", slow_health)
    monkeypatch.setattr(life, "DRAIN_GRACE_SECONDS", 0.05)
    reader = threading.Thread(target=lambda: replies.append(request(url, "api/health")))
    reader.start()
    try:
        assert entered.wait(5)
        first.server_close()
        t.join(5)
        assert not first.lifetime.closed.is_set()
        assert applock.is_running(a.home)
        assert not (a.home / "app.port").exists()
        with pytest.raises(RuntimeError, match="active or retiring"):
            api.start_server(b.db_path, b, port=0)
    finally:
        release.set()
        reader.join(5)
        assert first.lifetime.closed.wait(5)
    assert replies == [(200, {"ok": True})]
    assert not applock.is_running(a.home)
    monkeypatch.undo()
    second, url, t = start(b)
    try:
        assert request(url, "api/health")[1]["files"] == 2
    finally:
        second.server_close()
        t.join(5)


def test_health_does_not_open_store_during_exclusive_maintenance(tmp_path):
    cfg = profile(tmp_path, "profile-alpha", 1)
    server, url, t = start(cfg)
    try:
        assert request(url, "api/health")[1]["files"] == 1
        with api._reserve_seal(require_idle=True) as reserved:
            assert reserved
            with patch.object(
                api.Handler, "_store", side_effect=AssertionError("store during maintenance")
            ):
                code, body = request(url, "api/health")
                assert code == 200 and body["ok"] and body["working"] and body["files"] == 1
        assert request(url, "api/health")[1]["files"] == 1
    finally:
        server.server_close()
        t.join(5)


def test_startup_integrity_check_respects_exclusive_maintenance(tmp_path):
    cfg = profile(tmp_path, "profile-alpha", 1)
    server, _url = api.start_server(cfg.db_path, cfg, port=0)
    entered, release = threading.Event(), threading.Event()

    def slow_check(path):
        assert path == cfg.db_path
        entered.set()
        if not release.wait(5):
            raise TimeoutError("test did not release integrity check")
        return {"ok": True}

    try:
        # A scheduled startup check must not open even a read-only Store
        # while seal, purge or another exclusive reservation is active.
        with patch("core.doctor.self_test", return_value={"ok": True}) as check:
            with api._reserve_seal(require_idle=True) as reserved:
                assert reserved
                api._startup_self_test(cfg.db_path)
                check.assert_not_called()

        with patch("core.doctor.self_test", side_effect=slow_check) as check:
            # A check that began first must keep the reservation unavailable
            # until its Store has been closed.
            worker = server.lifetime.spawn("test-doctor", api._startup_self_test, (cfg.db_path,))
            assert worker is not None
            try:
                assert entered.wait(5)
                with api._reserve_seal(require_idle=True) as reserved:
                    assert not reserved
            finally:
                release.set()
                worker.join(5)
            assert not worker.is_alive()
            check.assert_called_once_with(cfg.db_path)
            with api._reserve_seal(require_idle=True) as reserved:
                assert reserved
    finally:
        release.set()
        server.server_close()


def test_profile_logs_tokens_and_vault_do_not_survive_restart(tmp_path):
    a = profile(tmp_path, "profile-alpha", 1)
    b = profile(tmp_path, "profile-beta", 1)
    first, _url, t = start(a)
    token = api.STATE.session_token
    vault.install(vault.Vault(b"A" * 32))
    api.STATE.log.write("synthetic profile alpha marker")
    first.server_close()
    t.join(5)
    assert vault.current() is None
    assert "synthetic profile alpha marker" in (a.home / "autofind.log").read_text(encoding="utf8")
    second, _url, t = start(b)
    try:
        assert api.STATE.session_token != token and vault.current() is None
        api.STATE.log.write("synthetic profile beta marker")
        assert "synthetic profile alpha marker" not in (b.home / "autofind.log").read_text(
            encoding="utf8"
        )
    finally:
        second.server_close()
        t.join(5)


def test_stopping_watcher_is_not_discarded_until_thread_returns(tmp_path):
    from core.indexing_service import configure_watcher
    from core.watch import Watcher

    cfg = profile(tmp_path, "profile-alpha", 1)
    # Synthetic thread simulates a watcher stuck in one still-running OCR batch.
    w = Watcher([str(tmp_path)], cfg, cfg.db_path)
    release = threading.Event()
    w._thread = threading.Thread(target=lambda: release.wait(5), daemon=True)
    w.state.running = True
    w._thread.start()

    class State:
        watch_lock = threading.Lock()
        watcher = w

    state = State()
    try:
        with patch.object(w, "stop", wraps=lambda: Watcher.stop(w, timeout=0.01)):
            result, error = configure_watcher(
                {"enabled": False}, cfg, cfg.db_path, state, list, None
            )
        assert result is None and error and state.watcher is w and w.state.running
    finally:
        release.set()
        w._thread.join(5)
    assert w.stop() is True
    result, error = configure_watcher({"enabled": False}, cfg, cfg.db_path, state, list, None)
    assert error is None and result["running"] is False and state.watcher is None
