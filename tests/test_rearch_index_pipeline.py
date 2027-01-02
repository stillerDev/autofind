from __future__ import annotations

import threading
from concurrent.futures import BrokenExecutor, Future
from pathlib import Path
from unittest.mock import patch

import pytest

from core import indexer
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_extract import _extract_text_job
from core.scanner import FileEntry
from core.store import Store


def doc(path, text):
    path.write_text(text * 8, encoding="utf-8")
    st = path.stat()
    return FileEntry(str(path), st.st_size, st.st_mtime, "text")


def config_for(tmp):
    return IndexConfig(home=tmp / "home", ocr_enabled=False)


class ImmediatePool:
    def __init__(self, func):
        self.func = func
        self.closed = False

    def submit(self, op, arg, config):
        f = Future()
        try:
            f.set_result(self.func(op, arg, config))
        except BaseException as exc:
            f.set_exception(exc)
        return f

    def shutdown(self, cancel_futures=False):
        self.closed = cancel_futures


def test_batch_read_error_preserves_other_files_and_old_row(tmp_path):
    e = HashingEmbedder()
    c = config_for(tmp_path)
    root = tmp_path / "corpus"
    root.mkdir()
    entries = [doc(root / f"doc{i}.txt", f"content{i} old unique ") for i in range(3)]
    with Store(c.db_path, e.name, e.dim) as store:
        config_index = indexer.run_index([root], c, store, e, workers=1)
        assert config_index.indexed == 3
        old_id = store.get_file(entries[1].path)["id"]
        old_text = store.file_text(old_id)
        for i in range(3):
            doc(Path(entries[i].path), f"content{i} new unique changed ")
        def flaky(entry, cfg, **kwargs):
            if entry.path == entries[1].path:
                raise PermissionError("synthetic read failure")
            return _extract_text_job(entry, cfg, **kwargs)
        pool = ImmediatePool(lambda op, arg, cfg: op(arg, cfg))
        with (
            patch("core.index_extract._worker_embedder", return_value=e),
            patch("core.index_extract._extract_text_job", side_effect=flaky),
            patch.object(indexer, "_open_pool", return_value=pool),
        ):
            result = indexer.run_index([root], c, store, e, workers=2, prune=True)
        assert pool.closed and result.indexed == 2 and result.failed == 1
        assert store.file_text(old_id) == old_text
        assert result.pruned == 0 and not store._new_paths
        recovered = indexer.run_index([root], c, store, e, workers=1)
        assert recovered.indexed == 1 and recovered.skipped == 2
        assert "new unique changed" in store.file_text(old_id)


def test_parent_rejects_file_changed_after_worker_prepared(tmp_path):
    e = HashingEmbedder()
    c = config_for(tmp_path)
    root = tmp_path / "corpus"
    root.mkdir()
    path = root / "doc.txt"
    entry = doc(path, "old original safe ")
    with Store(c.db_path, e.name, e.dim) as store:
        indexer.run_index([root], c, store, e, workers=1)
        old_id = store.get_file(entry.path)["id"]
        original = store.file_text(old_id)
        doc(path, "intermediate changed content ")
        def mutate_after_extract(op, arg, cfg):
            out = op(arg, cfg)
            doc(path, "final content after worker returned snapshot ")
            return out
        pool = ImmediatePool(mutate_after_extract)
        with patch("core.index_extract._worker_embedder", return_value=e), patch.object(indexer, "_open_pool", return_value=pool):
            stats = indexer.run_index([root], c, store, e, workers=2)
        assert pool.closed and stats.failed == 1 and stats.indexed == 0
        assert store.file_text(old_id) == original
        assert "file changed during indexing" in stats.errors[0][1]
        assert indexer.run_index([root], c, store, e, workers=1).indexed == 1
        assert "final content" in store.file_text(old_id)


@pytest.mark.parametrize("batched", ["0", "1"])
def test_cancel_after_checkpoint_retains_files_and_suppresses_prune(tmp_path, monkeypatch, batched):
    monkeypatch.setenv("AUTOFIND_BATCH_FILE_WRITES", batched)
    e = HashingEmbedder()
    c = config_for(tmp_path)
    root = tmp_path / "corpus"
    root.mkdir()
    old = doc(root / "old.txt", "old saved document content ")
    with Store(c.db_path, e.name, e.dim) as store:
        indexer.run_index([root], c, store, e, workers=1)
        old_id = store.get_file(old.path)["id"]
        Path(old.path).unlink()  # prune only after a complete run
        for i in range(12):
            doc(root / f"new{i:02d}.txt", f"new unique document {i} ")
        cancelled = threading.Event()
        pool = ImmediatePool(lambda op, arg, cfg: op(arg, cfg))
        def progress(done, total, status, _path):
            if total and status not in ("scan", "finalize") and done >= 5:
                cancelled.set()
        with (
            patch("core.index_extract._worker_embedder", return_value=e),
            patch.object(indexer, "_open_pool", return_value=pool),
            pytest.raises(indexer.IndexCancelled),
        ):
            indexer.run_index([root], c, store, e, workers=2, prune=True, commit_every=2,
                              progress=progress, cancel_check=cancelled.is_set)
        assert pool.closed and not store._new_paths and not store.conn.in_transaction
        assert store.get_file(old.path)["id"] == old_id
        committed = store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] - 1
        assert 4 <= committed <= 5
        resumed = indexer.run_index([root], c, store, e, workers=1, prune=True)
        assert resumed.skipped == committed and resumed.indexed == 12 - committed
        assert resumed.pruned == 1
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_submit_crash_budget_and_short_result_do_not_lose_jobs(tmp_path):
    e = HashingEmbedder()
    c = config_for(tmp_path)
    root = tmp_path / "corpus"
    root.mkdir()
    for i in range(15):
        doc(root / f"doc{i:02d}.txt", f"synthetic content {i} ")
    class BrokenSubmit(ImmediatePool):
        def submit(self, *_):
            raise BrokenExecutor("synthetic submit crash")
    first = BrokenSubmit(None)
    second = ImmediatePool(lambda *_: [])
    with Store(c.db_path, e.name, e.dim) as store:
        with patch.object(indexer, "_open_pool", side_effect=[first, second]):
            stats = indexer.run_index([root], c, store, e, workers=2)
        assert first.closed and second.closed
        assert stats.worker_restarts == 1 and stats.integrity == "ok"
        assert stats.indexed == 15 and stats.failed == 0
        assert store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 15
        assert not store._new_paths


@pytest.mark.parametrize("batched", ["0", "1"])
def test_real_pool_cancel_and_resume(tmp_path, monkeypatch, batched):
    monkeypatch.setenv("AUTOFIND_BATCH_FILE_WRITES", batched)
    e = HashingEmbedder()
    c = config_for(tmp_path)
    root = tmp_path / "corpus"
    root.mkdir()
    for i in range(30):
        doc(root / f"doc{i:02d}.txt", f"synthetic process pool document {i} ")
    cancelled = threading.Event()
    def progress(done, total, status, _path):
        if total and status != "scan" and done >= 5:
            cancelled.set()
    with Store(c.db_path, e.name, e.dim) as store:
        with pytest.raises(indexer.IndexCancelled):
            indexer.run_index([root], c, store, e, workers=2, commit_every=2,
                              progress=progress, cancel_check=cancelled.is_set)
        count = store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        assert 4 <= count <= 5
        assert not store._new_paths and not store.conn.in_transaction
    # Re-open the durable database: the test does not rely on an in-memory
    # connection or stale Store markers to resume interrupted work.
    with Store(c.db_path, e.name, e.dim) as store:
        resumed = indexer.run_index([root], c, store, e, workers=2)
        assert resumed.skipped == count and resumed.indexed == 30 - count
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_mixed_scheduler_caps_input_bytes_and_scanner_preview(tmp_path):
    # Unit seam: substitute metadata sizes, no huge fixture allocations.
    from types import SimpleNamespace
    e = HashingEmbedder()
    c = config_for(tmp_path)
    stats = indexer.IndexStats()
    store = SimpleNamespace(commit=lambda: None, end_new=lambda _path: None)
    produced = 0
    peak = 0
    first_submit_at = []

    def source():
        nonlocal produced
        for i in range(1200):
            produced += 1
            yield i, SimpleNamespace(path=f"heavy{i}.pdf", kind="pdf", size=8 * 1024**2)

    class CapturingPool:
        def submit(self, *_):
            if not first_submit_at:
                first_submit_at.append(produced)
            f = Future()
            f.set_result({"status": "name-only"})
            return f

        def shutdown(self, cancel_futures=False):
            assert cancel_futures

    def watched_wait(futures, **_kw):
        nonlocal peak
        peak = max(peak, sum(weight for _, weight in futures.values()))
        one = next(iter(futures))
        return {one}, set(futures) - {one}

    with (
        patch.object(indexer, "_open_pool", return_value=CapturingPool()),
        patch.object(indexer, "_store_prepared", return_value="name-only"),
        patch.object(indexer, "assert_snapshot_current"),
        patch.object(indexer, "wait", side_effect=watched_wait),
    ):
        indexer._run_extraction_stream(source(), c, store, e, None, stats, None, 100,
                                     workers=2, interactive=False)
    assert first_submit_at == [1000]
    assert produced == 1200
    assert peak <= 16 * 1024**2


def test_parallel_sealed_rename_preserves_metadata_and_exclusions(tmp_path):
    from core import vault
    e = HashingEmbedder()
    c = config_for(tmp_path)
    root = tmp_path / "corpus"
    root.mkdir()
    original = doc(root / "old.txt", "sealed rename unique content ")
    prior = vault.current()
    try:
        vault.install(None)
        with Store(c.db_path, e.name, e.dim) as store:
            indexer.run_index([root], c, store, e, workers=1)
            fid = store.get_file(original.path)["id"]
            store.set_note(fid, "keep personal metadata")
            store.set_pin(fid, True)
            store.commit()
            vault.install(vault.Vault(b"x" * 32))
            store.seal_index()
            new_path = root / "renamed.txt"
            Path(original.path).rename(new_path)
            fresh = doc(root / "fresh.txt", "new sealed content unique ")
            hidden = root / ".git"
            hidden.mkdir()
            excluded = doc(hidden / "private.txt", "excluded code metadata ")
            stats = indexer.run_index([root], c, store, e, workers=2, prune=True)
            assert stats.failed == 0 and stats.indexed == 1 and stats.skipped == 1
            assert store.get_file(str(new_path))["id"] == fid
            assert store.get_file(original.path) is None
            assert store.get_file(excluded.path) is None
            assert store.notes_for([fid]) == {fid: "keep personal metadata"}
            assert fid in store.pinned_ids()
            assert "new sealed content" in store.file_text(store.get_file(fresh.path)["id"])
            assert all(vault.Vault.is_sealed(row[0]) for row in store.conn.execute("SELECT data FROM file_texts"))
            assert not list(c.home.glob("index.db.nameidx*"))
            assert not store._new_paths
    finally:
        vault.install(prior)
