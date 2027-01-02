"""Exercise browser-facing stop, checkpoint retention and retry on isolated files."""
import json
import os
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from core import api, indexer, scanner
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


@pytest.mark.parametrize("phase", ["scan", "extract", "empty-dirs", "filtered"])
def test_stop_named_job_and_resume(tmp_path, monkeypatch, phase):
    cfg = IndexConfig(home=tmp_path / "home", ocr_enabled=False, extract_workers=1)
    cfg.ensure_home()
    root = tmp_path / "files"
    root.mkdir()
    seed = root / "already-indexed.txt"
    seed.write_text("Previously committed document containing a persistent checkpoint note.", encoding="utf-8")
    embed = HashingEmbedder()
    run = indexer.run_index
    with Store(cfg.db_path, embed.name, embed.dim) as store:
        run([root], cfg, store, embed, workers=1)
        seed_id = store.get_file(str(seed))["id"]
    seed.unlink()
    for i in range(24):
        (root / f"note-{i}.txt").write_text(f"Unique synthetic search result for named cancellation job: {i}", encoding="utf-8")

    at_boundary, release = threading.Event(), threading.Event()

    # A browser stop must reach the filesystem walk even before 256 files
    # pass filtering and the normal metadata/progress checkpoint can run.
    visited = 0

    def sparse_step():
        nonlocal visited
        visited += 1
        if not at_boundary.is_set():
            at_boundary.set()
            assert release.wait(10)

    if phase == "empty-dirs":
        for i in range(32):
            (root / f"empty-{i}").mkdir()
        scandir = os.scandir

        def observe_dir(path):
            if isinstance(path, str) and os.path.dirname(path) == str(root):
                sparse_step()
            return scandir(path)

        monkeypatch.setattr(os, "scandir", observe_dir)
    elif phase == "filtered":
        for i in range(256):
            (root / f"short-{i}.txt").touch()
        bind_privacy = scanner.child_privacy_matcher

        def observe_directory(directory, *args):
            child_reason = bind_privacy(directory, *args)

            def observe_entry(name):
                if name.startswith("short-"):
                    sparse_step()
                return child_reason(name)

            return observe_entry

        monkeypatch.setattr(scanner, "child_privacy_matcher", observe_directory)

    def at_progress(*args, progress, **kwargs):
        def observe(done, total, status, path):
            progress(done, total, status, path)
            match = (phase == "scan" and status == "scan") or (phase == "extract" and total and done >= 5 and status != "finalize")
            if match and not at_boundary.is_set():
                at_boundary.set()
                assert release.wait(10)
        return run(*args, **kwargs, progress=observe, commit_every=2)

    monkeypatch.setattr(indexer, "run_index", at_progress)
    monkeypatch.setattr(api, "get_embedder", lambda *_: embed)
    monkeypatch.setattr(api, "get_visual_embedder", lambda *_: None)
    server, base = api.start_server(cfg.db_path, cfg, port=0)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()

    def request(endpoint, payload=None, headers=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = Request(base + endpoint, data=data, headers={
            "Content-Type": "application/json", "Origin": base,
            "X-AutoFind-Token": api.STATE.session_token, **(headers or {})
        })
        try:
            with urlopen(req, timeout=5) as r:
                return r.status, json.load(r)
        except HTTPError as e:
            return e.code, json.load(e)

    def complete():
        end = time.monotonic() + 10
        while time.monotonic() < end:
            code, info = request("/api/progress")
            assert code == 200 and not info["error"], info
            if not info["running"]:
                return info
            time.sleep(.025)
        pytest.fail("fixture job failed to finish")

    try:
        index = {"roots": [str(root)], "prune": True}
        code, started = request("/api/index", index)
        assert code == 202 and at_boundary.wait(10), started
        token = {"job_id": started["job_id"]}
        stop = "/api/index/cancel"
        assert request(stop)[0] == 405
        assert request(stop, token, {"X-AutoFind-Token": ""})[0] == 403
        assert request(stop, token, {"Origin": "https://not-local.example"})[0] == 403
        assert request(stop, {})[0] == 400
        assert request(stop, {**token, "roots": [str(root)]})[0] == 400
        assert request(stop, {"job_id": "0"*32})[0] == 409
        assert not request("/api/progress")[1]["cancel_requested"]
        assert request(stop, token)[0] == request(stop, token)[0] == 202
        _, pending = request("/api/progress")
        assert pending["running"] and pending["cancel_requested"]
        release.set()
        cancelled = complete()
        assert cancelled["status"] == "cancelled" and cancelled["result"] is None
        with Store(cfg.db_path, embed.name, embed.dim) as store:
            assert store.get_file(str(seed))["id"] == seed_id  # no partial prune
            committed = store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] - 1
        if phase == "empty-dirs":
            assert visited == 1
        elif phase == "filtered":
            assert 1 <= visited <= 64
        if phase != "extract":
            assert committed == 0
        else:
            assert 4 <= committed <= 5
        code, second = request("/api/index", index)
        assert code == 202 and second["job_id"] != token["job_id"]
        assert request(stop, token)[0] == 409
        final = complete()
        assert not final["cancel_requested"]
        assert final["result"]["indexed"] == 24 - committed
        assert final["result"]["skipped"] == committed and final["result"]["pruned"] == 1
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def test_stop_during_wide_directory_enumeration_closes_handle(tmp_path, monkeypatch):
    cfg = IndexConfig(home=tmp_path / "home", ocr_enabled=False, extract_workers=1)
    cfg.ensure_home()
    root = tmp_path / "wide"
    root.mkdir()
    for i in range(192):
        (root / f"tiny-{i}").touch()

    stream = os.scandir(root)
    count = 0
    closed = False
    cancel = threading.Event()

    class ObservedDirectory:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            nonlocal closed
            closed = True
            stream.close()

        def __iter__(self):
            nonlocal count
            for entry in stream:
                count += 1
                cancel.set()
                yield entry

    scandir = os.scandir
    monkeypatch.setattr(os, "scandir", lambda path: ObservedDirectory() if str(path) == str(root) else scandir(path))
    embed = HashingEmbedder()
    try:
        with Store(cfg.db_path, embed.name, embed.dim) as store, pytest.raises(indexer.IndexCancelled):
            indexer.run_index([root], cfg, store, embed, workers=1, cancel_check=cancel.is_set)
    finally:
        stream.close()
    assert 1 <= count <= 64
    assert closed
