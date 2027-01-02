"""A name-only prepared batch need not visit an extraction process."""
from __future__ import annotations

import threading
from concurrent.futures import BrokenExecutor, Future

import pytest

from core import indexer
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


class ImmediatePool:
    def __init__(self, *, crash=False):
        self.submitted = []
        self.closed = False
        self.crash = crash

    def submit(self, op, jobs, cfg):
        self.submitted.append(jobs)
        if self.crash:
            raise BrokenExecutor("synthetic transport failure")
        f = Future()
        f.set_result(op(jobs, cfg))
        return f

    def shutdown(self, cancel_futures=False):
        self.closed = cancel_futures


def files(root, *, docs=0):
    root.mkdir()
    for i in range(145):
        (root / f"clip{i:03d}.mp4").write_bytes(b"synthetic name-only media")
    for i in range(docs):
        (root / f"report{i:03d}.txt").write_text(f"Invoice document needle{i:03d} " * 20)


@pytest.fixture()
def environment(tmp_path, monkeypatch):
    cfg = IndexConfig(home=tmp_path / "home", ocr_enabled=False, extract_workers=2)
    cfg.ensure_home()
    embed = HashingEmbedder()
    monkeypatch.setattr(indexer, "_interactive_workers", lambda n: n)
    monkeypatch.setattr("core.index_extract._worker_embedder", lambda: embed)
    monkeypatch.setenv("AUTOFIND_LOCAL_NAME_ONLY_BATCHES", "1")
    return cfg, embed


@pytest.mark.parametrize("enabled", ["0", "1"])
def test_name_only_uses_no_extractor_but_preserves_per_file_writes(tmp_path, monkeypatch, environment, enabled):
    cfg, embed = environment
    monkeypatch.setenv("AUTOFIND_LOCAL_NAME_ONLY_BATCHES", enabled)
    root = tmp_path / "source"
    files(root)
    pool = ImmediatePool()
    monkeypatch.setattr(indexer, "_open_pool", lambda *_args, **_kw: pool)
    with Store(cfg.db_path, embed.name, embed.dim) as store:
        stats = indexer.run_index([root], cfg, store, embed, prune=True, interactive=True)
        assert stats.indexed == 145 and not stats.failed and not store._new_paths
        assert (len(pool.submitted) == 0) == (enabled == "1")
        rows = store.conn.execute("SELECT id,name,kind,sha256 FROM files ORDER BY name").fetchall()
        assert len(rows) == 145 and all(row["kind"] == "other" and row["sha256"] == "" for row in rows)
        ids = {row["name"]: row["id"] for row in rows}
        assert store.conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0
        pool.submitted.clear()
        (root / "clip000.mp4").write_bytes(b"updated size")
        stats = indexer.run_index([root], cfg, store, embed, prune=True, interactive=True)
        assert stats.indexed == 1 and stats.skipped == 144
        assert dict(store.conn.execute("SELECT name,id FROM files")) == ids
        assert indexer.run_index([root], cfg, store, embed, prune=True).skipped == 145


@pytest.mark.parametrize("crash", [False, True])
def test_mixed_jobs_keep_existing_pool_and_recovery(tmp_path, monkeypatch, environment, crash):
    cfg, embed = environment
    root = tmp_path / "source"
    files(root, docs=8)
    pools = [ImmediatePool(crash=crash), ImmediatePool()]
    opened = iter(pools)
    monkeypatch.setattr(indexer, "_open_pool", lambda *_args, **_kw: next(opened))
    with Store(cfg.db_path, embed.name, embed.dim) as store:
        stats = indexer.run_index([root], cfg, store, embed, interactive=True)
        assert stats.indexed == 153 and not stats.failed and not store._new_paths
        assert stats.worker_restarts == int(crash)
        submitted = [jobs for pool in pools for jobs in pool.submitted]
        assert any(all(e.kind == "other" for _, e in jobs) for jobs in submitted)
        assert any(any(e.kind != "other" for _, e in jobs) for jobs in submitted)
        assert sum(len(jobs) for jobs in submitted) == 153 + (len(submitted[0]) if crash else 0)
        docs = store.conn.execute("SELECT id,name FROM files WHERE kind='text' ORDER BY name").fetchall()
        assert len(docs) == 8
        for i, row in enumerate(docs):
            assert f"needle{i:03d}" in store.file_text(row["id"])
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_local_ready_result_still_rechecks_snapshot(tmp_path, monkeypatch, environment):
    cfg, embed = environment
    root = tmp_path / "source"
    files(root)
    monkeypatch.setattr(indexer, "_open_pool", lambda *_args, **_kw: ImmediatePool())
    extract = indexer._extract_batch_job
    changed = []

    def extraction(jobs, cfg):
        result = extract(jobs, cfg)
        if not changed:
            changed.append(jobs[0][1].path)
            with open(changed[0], "ab") as out:
                out.write(b"more bytes")
        return result

    # _job_batches captures its operation directly from index_pool.
    monkeypatch.setattr("core.index_pool._extract_batch_job", extraction)
    with Store(cfg.db_path, embed.name, embed.dim) as store:
        stats = indexer.run_index([root], cfg, store, embed, interactive=True)
        assert stats.indexed == 144 and stats.failed == 1
        assert "file changed during indexing" in stats.errors[0][1]
        assert store.get_file(changed[0]) is None
        assert indexer.run_index([root], cfg, store, embed, interactive=True).indexed == 1


def test_local_queue_cancellation_does_not_commit_unreported_files_or_prune(tmp_path, monkeypatch, environment):
    cfg, embed = environment
    root = tmp_path / "source"
    root.mkdir()
    expired = root / "expired.txt"
    expired.write_text("Old checkpoint note " * 10)
    event = threading.Event()
    pool = ImmediatePool()
    monkeypatch.setattr(indexer, "_open_pool", lambda *_args, **_kw: pool)
    with Store(cfg.db_path, embed.name, embed.dim) as store:
        assert indexer.run_index([root], cfg, store, embed, workers=1).indexed == 1
        old_id = store.get_file(str(expired))["id"]
        expired.unlink()
        for i in range(140):
            (root / f"media{i}.mp4").touch()

        def report(done, total, status, _path):
            if total and status not in ("scan", "finalize") and done >= 5:
                event.set()

        with pytest.raises(indexer.IndexCancelled):
            indexer.run_index([root], cfg, store, embed, prune=True, progress=report,
                              cancel_check=event.is_set, commit_every=2, interactive=True)
        assert pool.closed and not pool.submitted
        assert not store.conn.in_transaction and not store._new_paths
        assert store.get_file(str(expired))["id"] == old_id
        committed = store.conn.execute("SELECT COUNT(*) FROM file_rows").fetchone()[0] - 1
        assert 4 <= committed <= 5
    with Store(cfg.db_path, embed.name, embed.dim) as store:
        resumed = indexer.run_index([root], cfg, store, embed, prune=True, interactive=True)
        assert resumed.skipped == committed and resumed.indexed == 140 - committed
        assert resumed.pruned == 1
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

@pytest.mark.parametrize("enabled", ["0", "1"])
def test_real_window_job_stop_and_resume_name_only(tmp_path, monkeypatch, enabled):
    from types import SimpleNamespace

    from core import api

    cfg = IndexConfig(home=tmp_path / "home", ocr_enabled=False, extract_workers=2)
    cfg.ensure_home()
    embed = HashingEmbedder()
    root = tmp_path / "source"
    files(root)
    monkeypatch.setenv("AUTOFIND_LOCAL_NAME_ONLY_BATCHES", enabled)
    monkeypatch.setattr(api, "get_embedder", lambda *_args: embed)
    monkeypatch.setattr(api, "get_visual_embedder", lambda *_args: None)
    monkeypatch.setattr(api.STATE, "log", SimpleNamespace(write=lambda *_args, **_kw: None))
    monkeypatch.setattr(api, "clear_search_cache", lambda: None)
    monkeypatch.setattr(indexer, "_interactive_workers", lambda n: n)
    run = indexer.run_index
    job = api.IndexJob()
    seen = []

    def interrupted(*args, progress, **kwargs):
        def observe(done, total, status, path):
            progress(done, total, status, path)
            if total and status not in ("scan", "finalize"):
                seen.append(path)
                if done == 5:
                    assert job.request_cancel(job.job_id)
        return run(*args, **kwargs, progress=observe, commit_every=2)

    with monkeypatch.context() as m:
        m.setattr(indexer, "run_index", interrupted)
        assert job.start([str(root)], cfg, cfg.db_path, True)
        job.thread.join(20)
        snap = job.snapshot()
        assert not snap["running"] and not snap["error"] and snap["status"] == "cancelled", snap
        assert len(seen) == 5
    with Store(cfg.db_path, embed.name, embed.dim, readonly=True) as store:
        first = dict(store.conn.execute("SELECT path,id FROM files"))
        assert 4 <= len(first) <= 5 and set(first).issubset(seen)
    assert job.start([str(root)], cfg, cfg.db_path, True)
    job.thread.join(20)
    snap = job.snapshot()
    assert not snap["running"] and not snap["error"], snap
    assert snap["result"]["indexed"] == 145 - len(first)
    assert snap["result"]["skipped"] == len(first)
    with Store(cfg.db_path, embed.name, embed.dim, readonly=True) as store:
        final = dict(store.conn.execute("SELECT path,id FROM files"))
        assert len(final) == 145 and all(final[p] == i for p, i in first.items())


def test_only_exhausted_bounded_preview_can_choose_local():
    import itertools

    from core.index_pool import _extend_name_only_preview
    from core.scanner import FileEntry

    def item(i, kind="other", path=None):
        return i, FileEntry(path or f"file{i}.mp4", 100, 1.0, kind)

    prefix = [item(0)]
    source = iter([item(1), item(2)])
    assert _extend_name_only_preview(prefix, source, max_entries=3)
    assert prefix == [item(0), item(1), item(2)]

    # A content task discovered after the first preview must prevent the local
    # route; nothing consumed while probing can disappear from the fallback.
    for budget, count, rest in (
        (1 << 20, 5, [item(1), item(2, "text"), item(3)]),
        (1 << 20, 2, [item(i) for i in range(1, 7)]),
        (512, 10, [item(1, path="a" * 2048), item(2)]),
    ):
        prefix = [item(0)]
        source = iter(rest)
        assert not _extend_name_only_preview(prefix, source, max_entries=count, byte_budget=budget)
        assert list(itertools.chain(prefix, source)) == [item(0), *rest]
