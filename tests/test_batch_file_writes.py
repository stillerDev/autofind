"""Opt-in batch savepoint for prepared index writes matches per-file isolation."""
from __future__ import annotations

import hashlib
import os
import shutil

import pytest

from core import indexer as indexer_mod
from core import store as store_mod
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_persist import PreparedReuseInvalid
from core.indexer import run_index
from core.store import Store


def write_tree(root, count, token):
    root.mkdir(parents=True, exist_ok=True)
    paths = []
    for number in range(count):
        path = root / f"doc{number}.txt"
        previous = path.stat().st_mtime if path.exists() else None
        path.write_bytes(f"{token} document {number} shared body line\n".encode() * 12)
        if previous is not None:
            os.utime(path, (previous + 5, previous + 5))
        paths.append(path)
    return paths


def fingerprint(store):
    """Order-independent content facts: IDs and write order are not semantics."""
    queries = {
        "files": (
            "SELECT d.path, f.name, f.char_mask, f.size, f.mtime, hex(f.sha256), f.kind, "
            "f.doc_date, f.text_hash, f.doc_date_checked_year, hex(f.doc_date_checked_hash) "
            "FROM file_rows f JOIN dirs d ON d.dir_id=f.dir_id ORDER BY d.path, f.name"
        ),
        "chunks": (
            "SELECT d.path, f.name, c.ord, c.start, c.len FROM chunks c "
            "JOIN file_rows f ON f.id=c.file_id JOIN dirs d ON d.dir_id=f.dir_id "
            "ORDER BY d.path, f.name, c.ord"
        ),
        "texts": "SELECT hex(hash), raw_len, block_size, length(data) FROM file_texts ORDER BY hash",
        "vectors": (
            "SELECT d.path, f.name, v.dim, hex(v.bits) FROM file_vectors v "
            "JOIN file_rows f ON f.id=v.file_id JOIN dirs d ON d.dir_id=f.dir_id "
            "ORDER BY d.path, f.name"
        ),
        "fts": "SELECT count(*) FROM chunks_fts",
        "fts_terms": (
            "SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH 'alpha OR beta OR invoice OR report'"
        ),
    }
    out = {}
    for name, sql in queries.items():
        rows = [tuple(row) for row in store.conn.execute(sql).fetchall()]
        out[name] = (len(rows), hashlib.sha256(repr(rows).encode("utf-8")).hexdigest()[:16])
    return out


def index_tree(tmp_path, name, root, flag, workers=1, **kwargs):
    if flag:
        os.environ["AUTOFIND_BATCH_FILE_WRITES"] = "1"
    else:
        os.environ.pop("AUTOFIND_BATCH_FILE_WRITES", None)
    try:
        config = IndexConfig(home=tmp_path / name, ocr_enabled=False)
        embedder = HashingEmbedder()
        with Store(config.db_path, embedder.name, embedder.dim) as store:
            stats = run_index([root], config, store, embedder, workers=workers, **kwargs)
            return {
                "stats": (stats.scanned, stats.indexed, stats.skipped, stats.failed,
                          stats.chunks, stats.duplicates),
                "errors": list(stats.errors),
                "fingerprint": fingerprint(store),
                "revision": store.get_meta("bm25_content_revision"),
            }
    finally:
        os.environ.pop("AUTOFIND_BATCH_FILE_WRITES", None)


@pytest.mark.parametrize("workers", [1, 2])
def test_batched_fresh_index_matches_per_file_index(tmp_path, workers):
    root = tmp_path / "tree"
    write_tree(root, 8, "alpha")
    baseline = index_tree(tmp_path, "off", root, False, workers=workers)
    batched = index_tree(tmp_path, "on", root, True, workers=workers)
    assert batched["stats"] == baseline["stats"]
    assert batched["errors"] == baseline["errors"] == []
    assert batched["fingerprint"] == baseline["fingerprint"]
    assert batched["stats"][1] == 8
    assert batched["revision"] and baseline["revision"]


@pytest.mark.parametrize("fts_rows", [None, 2])
def test_mid_batch_failure_replays_isolated_file(tmp_path, monkeypatch, fts_rows):
    root = tmp_path / "tree"
    paths = write_tree(root, 6, "alpha")
    # Establish existing rows, then change every file so all six are rewritten.
    first = IndexConfig(home=tmp_path / "seed", ocr_enabled=False)
    embedder = HashingEmbedder()
    with Store(first.db_path, embedder.name, embedder.dim) as store:
        run_index([root], first, store, embedder, workers=1)
        old = {path.name: dict(store.get_file(str(path))) for path in paths}
        rejected_id = int(old["doc3.txt"]["id"])
        store.conn.execute(
            "CREATE TRIGGER reject_doc3 BEFORE INSERT ON chunks "
            f"WHEN NEW.file_id = {rejected_id} BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
        )
        store.commit()
    write_tree(root, 6, "beta")

    if fts_rows is not None:
        monkeypatch.setattr(store_mod, "FTS_WRITE_BATCH_ROWS", fts_rows)
    # Copy the seeded database so both arms start from identical rows.
    results = {}
    for arm in ("off", "on"):
        home = tmp_path / arm
        home.mkdir()
        for suffix in ("", "-wal", "-shm"):
            source = first.db_path.with_name(first.db_path.name + suffix)
            if source.exists():
                shutil.copy2(source, home / ("index.db" + suffix))
        if arm == "on":
            os.environ["AUTOFIND_BATCH_FILE_WRITES"] = "1"
        else:
            os.environ.pop("AUTOFIND_BATCH_FILE_WRITES", None)
        try:
            config = IndexConfig(home=home, ocr_enabled=False)
            with Store(config.db_path, embedder.name, embedder.dim) as store:
                stats = run_index([root], config, store, embedder, workers=1)
                row = store.get_file(str(paths[3]))
                results[arm] = {
                    "stats": (stats.indexed, stats.failed, stats.chunks),
                    "errors": list(stats.errors),
                    "fingerprint": fingerprint(store),
                    "rejected_sha": bytes(row["sha256"]),
                    "rejected_text": store.file_text(int(row["id"])),
                    "rejected_search": bool(store.bm25("alpha", 10)),
                    "new_search": bool(store.bm25("beta", 10)),
                }
        finally:
            os.environ.pop("AUTOFIND_BATCH_FILE_WRITES", None)
    off, on = results["off"], results["on"]
    assert on["stats"] == off["stats"]
    assert on["stats"][:2] == (5, 1)
    assert on["fingerprint"] == off["fingerprint"]
    assert on["rejected_sha"] == bytes(old["doc3.txt"]["sha256"])
    assert "alpha" in on["rejected_text"] and "beta" not in on["rejected_text"]
    assert on["rejected_search"] and on["new_search"]
    assert [name for _, name in on["errors"]] == [name for _, name in off["errors"]]


def test_stale_reuse_hint_inside_batch_replays_without_claiming_skip(tmp_path, monkeypatch):
    root = tmp_path / "tree"
    paths = write_tree(root, 4, "alpha")
    baseline = index_tree(tmp_path, "off", root, False)

    original = indexer_mod._store_prepared
    target = str(paths[2])
    raised = []

    def stale_once(entry, prepared, store, stats, allow_stale_rename=True, *, force=False, atomic=True):
        if entry.path == target and not raised and not atomic:
            raised.append(entry.path)
            raise PreparedReuseInvalid("synthetic stale hint")
        return original(entry, prepared, store, stats, allow_stale_rename, force=force, atomic=atomic)

    monkeypatch.setattr("core.indexer._store_prepared", stale_once)
    batched = index_tree(tmp_path, "on", root, True)
    assert raised == [target]
    assert batched["stats"] == baseline["stats"]
    assert batched["stats"][1] == 4 and batched["stats"][3] == 0
    assert batched["fingerprint"] == baseline["fingerprint"]


def test_rejected_batch_restores_pending_revision_and_fts_of_earlier_batch(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("AUTOFIND_BATCH_FILE_WRITES", "1")
    monkeypatch.setenv("AUTOFIND_BATCH_CONTENT_REVISION", "1")
    # Keep both groups in one real writer transaction independently of machine
    # load; checkpoint by count, not the elapsed-time fallback.
    monkeypatch.setattr(indexer_mod, "time", SimpleNamespace(
        perf_counter=indexer_mod.time.perf_counter, monotonic=lambda: 0.0,
    ))
    root = tmp_path / "tree"
    write_tree(root, 66, "alpha")
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    embedder = HashingEmbedder()
    original = indexer_mod._store_prepared
    successes = []
    rejected = []

    with Store(config.db_path, embedder.name, embedder.dim) as writer:
        fid = writer.upsert_file(str(tmp_path / "seed.txt"), 13, 1, "seed", "text")
        writer.replace_chunks(fid, "original body")
        writer.commit()
        before = int(writer.get_meta("bm25_content_revision"))

        def fail_second_group(entry, prepared, store, stats, *args, atomic=True, **kwargs):
            if len(successes) == 64:
                if not atomic:
                    assert int(store.get_meta("bm25_content_revision")) > before
                    assert store.bm25("alpha", 100)  # flushes prior group's FTS
                rejected.append(atomic)
                raise RuntimeError("rejected synthetic group")
            status = original(entry, prepared, store, stats, *args, atomic=atomic, **kwargs)
            successes.append(entry.path)
            return status

        monkeypatch.setattr(indexer_mod, "_store_prepared", fail_second_group)
        stats = run_index([root], config, writer, embedder, workers=1)
        assert (stats.indexed, stats.failed) == (64, 2)
        assert rejected == [False, True, True]
        with Store(writer.path, embedder.name, embedder.dim, readonly=True) as reader:
            assert int(reader.get_meta("bm25_content_revision")) > before
            assert len(reader.bm25("alpha", 100)) == 64
            assert len(reader.bm25("original", 100)) == 1
            assert reader.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.parametrize("mode", ["quiet", "progress", "cancel", "interactive"])
def test_only_quiet_offline_run_uses_batch_savepoint(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("AUTOFIND_BATCH_FILE_WRITES", "1")
    root = tmp_path / "tree"
    write_tree(root, 6, "alpha")
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    embedder = HashingEmbedder()
    options = {
        "quiet": {}, "progress": {"progress": lambda *args: None},
        "cancel": {"cancel_check": lambda: False}, "interactive": {"interactive": True},
    }[mode]
    with Store(config.db_path, embedder.name, embedder.dim) as writer:
        statements = []
        writer.conn.set_trace_callback(statements.append)
        stats = run_index([root], config, writer, embedder, workers=1, **options)
        writer.conn.set_trace_callback(None)
        assert (stats.indexed, stats.failed) == (6, 0)
        batches = statements.count("SAVEPOINT autofind_file_batch")
        files = statements.count("SAVEPOINT autofind_file_write")
        assert (batches, files) == ((1, 0) if mode == "quiet" else (0, 6))


def test_progress_exception_can_only_commit_reported_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_BATCH_FILE_WRITES", "1")
    root = tmp_path / "tree"
    write_tree(root, 6, "alpha")
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    embedder = HashingEmbedder()
    reported = []

    def progress(done, total, status, path):
        if total and status not in ("scan", "finalize"):
            reported.append((done, path))
            raise RuntimeError("synthetic callback failure")

    with Store(config.db_path, embedder.name, embedder.dim) as writer:
        with pytest.raises(RuntimeError, match="synthetic callback failure"):
            run_index([root], config, writer, embedder, workers=1, commit_every=1, progress=progress)
        assert len(reported) == 1 and reported[0][0] == 1
        assert not writer.conn.in_transaction and not writer._new_paths
    with Store(config.db_path, embedder.name, embedder.dim, readonly=True) as reader:
        assert reader.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
        assert reader.get_file(reported[0][1]) is not None
        assert len(reader.bm25("alpha", 10)) == 1


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit, indexer_mod.IndexCancelled])
def test_batch_interrupt_is_not_replayed(tmp_path, monkeypatch, interrupt):
    monkeypatch.setenv("AUTOFIND_BATCH_FILE_WRITES", "1")
    root = tmp_path / "tree"
    write_tree(root, 6, "alpha")
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    embedder = HashingEmbedder()
    original = indexer_mod._store_prepared
    calls = []

    def stop_second(entry, prepared, store, stats, *args, atomic=True, **kwargs):
        calls.append(atomic)
        if len(calls) == 2:
            raise interrupt("synthetic interruption")
        return original(entry, prepared, store, stats, *args, atomic=atomic, **kwargs)

    monkeypatch.setattr(indexer_mod, "_store_prepared", stop_second)
    with Store(config.db_path, embedder.name, embedder.dim) as writer:
        with pytest.raises(interrupt, match="synthetic interruption"):
            run_index([root], config, writer, embedder, workers=1)
        assert calls == [False, False]
        assert not writer.conn.in_transaction and not writer._new_paths
        assert not writer._pending_fts_rows
    with Store(config.db_path, embedder.name, embedder.dim, readonly=True) as reader:
        assert reader.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 0
        assert not reader.bm25("alpha", 10)
