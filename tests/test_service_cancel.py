import json
import threading
import time
import urllib.request

from core import api, indexer
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


def test_active_service_index_job_cancels_and_keeps_commit_on_shutdown(tmp_path, monkeypatch):
    cfg = IndexConfig(home=tmp_path / "home")
    cfg.ensure_home()
    root = tmp_path / "corpus"
    root.mkdir()
    e = HashingEmbedder()
    with Store(cfg.db_path, e.name, e.dim):
        pass
    entered = threading.Event()
    cancelled = threading.Event()

    def checkpointed_job(roots, config, store, embedder, visual, **kwargs):
        cancel_check = kwargs["cancel_check"]
        assert cancel_check is not None
        fid = store.upsert_file(str(root / "committed.txt"), 10, 1, "committed", "text")
        store.replace_chunks(fid, "committed synthetic text")
        store.commit()
        entered.set()
        deadline = time.monotonic() + 5
        while not cancel_check():
            if time.monotonic() >= deadline:
                raise RuntimeError("shutdown did not signal index job")
            time.sleep(0.01)
        cancelled.set()
        raise indexer.IndexCancelled("indexing cancelled")

    monkeypatch.setattr(indexer, "run_index", checkpointed_job)
    server, base = api.start_server(cfg.db_path, cfg, port=0)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    job = api.STATE.job
    try:
        req = urllib.request.Request(
            base + "api/index",
            data=json.dumps({"roots": [str(root)]}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            assert res.status == 202
        assert entered.wait(5)
    finally:
        server.server_close()
        t.join(5)
    assert cancelled.is_set() and server.lifetime.closed.wait(5)
    assert job.status == "cancelled" and not job.running and job.error is None
    with Store(cfg.db_path, e.name, e.dim, readonly=True) as reader:
        assert reader.get_file(str(root / "committed.txt")) is not None
