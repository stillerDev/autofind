"""Synthetic Store/FTS5 compaction experiment; never open a real profile."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
QUERIES = (
    "invoice",
    "term0037",
    "term0531 OR term0722",
    "revision001",
    "sampledoc000071",
    "r\u00e9sum\u00e9",
)
BUDGET = 64
MAX_DB_BYTES = 45 * 1024**2  # leave headroom for VACUUM transient copy


def document(i, rev):
    tokens = [f"term{(i * 131 + j * 17 + rev * 113) % 2048:04d}" for j in range(72)]
    return f"invoice r\u00e9sum\u00e9 sampledoc{i:06d} revision{rev:03d} " + " ".join(tokens)


def p95(items):
    return sorted(items)[max(0, (len(items) * 95 + 99) // 100 - 1)] if items else 0.0


def percentile_summary(items):
    return {
        "n": len(items),
        "p50_ms": statistics.median(items) if items else 0,
        "p95_ms": p95(items),
        "max_ms": max(items, default=0),
    }


def fts_state(conn):
    return {
        "segments": conn.execute("SELECT COUNT(DISTINCT segid) FROM chunks_fts_idx").fetchone()[0],
        "fts_data_bytes": conn.execute(
            "SELECT COALESCE(SUM(length(block)),0) FROM chunks_fts_data"
        ).fetchone()[0],
        "page_count": conn.execute("PRAGMA page_count").fetchone()[0],
        "free_pages": conn.execute("PRAGMA freelist_count").fetchone()[0],
    }


def fingerprint(store):
    out = {}
    sqls = [
        "SELECT id,path,size,mtime,sha256,kind,doc_date,text_hash FROM files ORDER BY id",
        "SELECT hash,raw_len,block_size,offsets,data FROM file_texts ORDER BY hash",
        "SELECT * FROM chunks ORDER BY id",
        "SELECT * FROM file_vectors ORDER BY file_id",
        "SELECT term,doc,cnt FROM chunks_vocab ORDER BY term",
    ]
    for q in sqls:
        sig = hashlib.sha256()
        for row in store.conn.execute(q):
            sig.update(repr(tuple(row)).encode("utf-8", "surrogatepass"))
        out[q.split(" FROM ")[-1].split()[0]] = sig.hexdigest()
    for q in QUERIES:
        # Exact digest of every matching row and score, plus production
        # Store.bm25 top-32 order. No tolerance for a changed ranking.
        sig = hashlib.sha256()
        for row in store.conn.execute(
            "SELECT rowid, bm25(chunks_fts) FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY rowid",
            (q,),
        ):
            sig.update(repr(tuple(row)).encode())
        sig.update(repr(store.bm25(q, 32)).encode())
        out[q] = sig.hexdigest()
    return out


def arm(home: Path, logical_root: Path, mode: str, docs: int):
    if home.exists():
        raise ValueError("benchmark refuses existing profiles")
    os.environ.update(
        AUTOFIND_HOME=str(home),
        AUTOFIND_EMBEDDER="hashing",
        AUTOFIND_NATIVE_HASHING="1",
        AUTOFIND_RAM_BM25="0",
        AUTOFIND_FAST_INDEX="0",
        AUTOFIND_INDEX_TEMP_MEMORY="0",
        AUTOFIND_GENERATION_CLOCK="0",
        AUTOFIND_BATCH_CONTENT_REVISION="0",
    )
    from core import chunker
    from core.config import IndexConfig
    from core.embed import HashingEmbedder
    from core.store import Store

    cfg = IndexConfig(home=home)
    cfg.ensure_home()
    embed = HashingEmbedder()
    process = psutil.Process()
    records = {}
    start = time.perf_counter()
    first_io = process.io_counters().write_bytes
    peak = 0
    sizes = {}
    timings = {"fresh_commits": [], "mixed_commits": [], "idle_merge": [], "compact_steps": []}
    phases = ["setup"]
    read_times: list[tuple[str, float]] = []
    read_errors = []
    reader_stop, reader_ready = threading.Event(), threading.Event()

    def sample_size():
        nonlocal peak
        db = cfg.db_path.stat().st_size
        wal = Path(str(cfg.db_path) + "-wal")
        wal_size = wal.stat().st_size if wal.exists() else 0
        peak = max(peak, db + wal_size)
        if peak > MAX_DB_BYTES:
            raise RuntimeError(f"synthetic database+WAL budget exceeded: {peak}")
        return db, wal_size

    def mark(stage, store):
        db, wal_size = sample_size()
        sizes[stage] = {"db": db, "wal": wal_size, **fts_state(store.conn)}
        records[stage] = {
            "ms": (time.perf_counter() - start) * 1000,
            "write_bytes": process.io_counters().write_bytes - first_io,
        }

    def reader():
        try:
            with Store(
                cfg.db_path, embed.name, embed.dim, readonly=True, ram_bm25=False
            ) as read_store:
                reader_ready.set()
                i = 0
                while not reader_stop.is_set():
                    phase = phases[0]
                    q = QUERIES[i % len(QUERIES)]
                    t = time.perf_counter()
                    read_store.conn.execute(
                        "SELECT rowid, bm25(chunks_fts) FROM chunks_fts "
                        "WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts) LIMIT 32",
                        (q,),
                    ).fetchall()
                    read_times.append((phase, (time.perf_counter() - t) * 1000))
                    i += 1
                    reader_stop.wait(0.005)
        except Exception as exc:
            read_errors.append(repr(exc))
            reader_ready.set()

    def index_one(store, ids, i, revision, fresh):
        text = document(i, revision)
        raw = text.encode("utf-8")
        spans = chunker.chunk_spans(chunker.normalize(text))
        vectors = embed.encode_passages([text[a:b] for a, b in spans])
        path = str(logical_root / f"dir{i // 256:03d}" / f"doc{i:06d}.txt")
        with store.file_savepoint():
            file_id, actual_fresh = store.upsert_prepared_file(
                path,
                len(raw),
                1700000000 + i + revision * 100000,
                hashlib.sha256(raw).digest(),
                "text",
                expect_new=fresh,
            )
            assert actual_fresh == fresh
            if not fresh:
                assert ids[i] == file_id
            store.replace_chunks(file_id, text, spans, vectors, fresh=actual_fresh, doc_date=None)
        ids[i] = file_id

    def commit(store, phase, writer_start):
        store.commit()
        timings[phase].append((time.perf_counter() - writer_start) * 1000)
        sample_size()

    def merge(store, pages, task):
        before = store.conn.total_changes
        t = time.perf_counter()
        store._begin_write()
        try:
            store.conn.execute(
                "INSERT INTO chunks_fts(chunks_fts,rank) VALUES('merge',?)", (pages,)
            )
            work = store.conn.total_changes - before
            store.commit()
        except BaseException:
            store.rollback()
            raise
        timings[task].append((time.perf_counter() - t) * 1000)
        sample_size()
        return work >= 2

    def idle(store):
        phases[0] = "idle"
        if mode == "1":
            merge(store, BUDGET, "idle_merge")
        # Same simulated quiet opportunity, with no pending foreground writer.
        time.sleep(0.005)

    ids = {}
    with Store(cfg.db_path, embed.name, embed.dim, ram_bm25=False) as store:
        conn = store.conn
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        config = dict(conn.execute("SELECT k,v FROM chunks_fts_config"))
        original = int(config.get("automerge", 4))
        assert original == 4, config
        if mode == "1":
            conn.execute("INSERT INTO chunks_fts(chunks_fts,rank) VALUES('automerge',0)")
            store.commit()
        mark("setup", store)
        reader_thread = threading.Thread(target=reader, daemon=True)
        reader_thread.start()
        try:
            assert reader_ready.wait(10) and not read_errors, read_errors
            phases[0] = "fresh"
            for batch_no, a in enumerate(range(0, docs, 256)):
                phases[0] = "fresh"
                t = time.perf_counter()
                for i in range(a, min(docs, a + 256)):
                    index_one(store, ids, i, 0, True)
                commit(store, "fresh_commits", t)
                if (batch_no + 1) % 8 == 0:
                    idle(store)
            mark("fresh", store)

            # 25% deleted, 30% updated, 5% added; deterministic mixed
            # watcher-sized transactions, not one unrealistic mega-commit.
            indices = list(range(docs))
            rng = random.Random(33127)
            rng.shuffle(indices)
            deleted = indices[: docs // 4]
            updated = indices[docs // 4 : docs // 4 + 3 * docs // 10]
            ops = (
                [("delete", i) for i in deleted]
                + [("update", i) for i in updated]
                + [("add", i) for i in range(docs, docs + docs // 20)]
            )
            rng.shuffle(ops)
            for batch_no, a in enumerate(range(0, len(ops), 32)):
                phases[0] = "mixed"
                t = time.perf_counter()
                for action, i in ops[a : a + 32]:
                    if action == "delete":
                        with store.file_savepoint():
                            store.drop_file(ids.pop(i))
                    else:
                        index_one(store, ids, i, 1, action == "add")
                commit(store, "mixed_commits", t)
                if (batch_no + 1) % 8 == 0:
                    idle(store)
            mark("mixed", store)
            pre_compact = fingerprint(store)

            phases[0] = "compact"
            if mode == "1":
                # Finish the same full compaction, not just deferred debt.
                # One negative start then positive continuations: SQLite's
                # documented incremental equivalent of optimize.
                more = merge(store, -BUDGET, "compact_steps")
                for _ in range(1000):
                    if not more:
                        break
                    more = merge(store, BUDGET, "compact_steps")
                else:
                    raise RuntimeError("incremental optimize exceeded budget")
                conn.execute(
                    "INSERT INTO chunks_fts(chunks_fts,rank) VALUES('automerge',?)", (original,)
                )
                store.commit()
            t = time.perf_counter()
            conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('optimize')")
            store.commit()
            timings["compact_steps"].append((time.perf_counter() - t) * 1000)
            mark("optimize", store)
            assert fingerprint(store) == pre_compact, "FTS logical results changed during merge"
            assert sizes["optimize"]["segments"] <= 1

            # Same whole-index physical compaction as compact --deep,
            # after readers finish so WAL is not pinned.
            reader_stop.set()
            reader_thread.join(10)
            assert not reader_thread.is_alive() and not read_errors, read_errors
            assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
            conn.execute("VACUUM")
            store.commit()
            assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
            mark("vacuum", store)
            conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('integrity-check')")
            store.commit()
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == len(ids)
            assert (
                int(dict(conn.execute("SELECT k,v FROM chunks_fts_config")).get("automerge", 4))
                == original
            )
            assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
            mark("final", store)
        finally:
            reader_stop.set()
            reader_thread.join(10)
    total_write = process.io_counters().write_bytes - first_io
    elapsed = (time.perf_counter() - start) * 1000
    print(
        json.dumps(
            {
                "mode": mode,
                "sqlite_version": sqlite3.sqlite_version,
                "fts_config_start": config,
                "docs_final": len(ids),
                "records": records,
                "sizes": sizes,
                "peak_db_wal": peak,
                "total_write": total_write,
                "total_ms": elapsed,
                "fingerprint": pre_compact,
                "write_latency": {k: percentile_summary(v) for k, v in timings.items()},
                "reader_latency": {
                    stage: percentile_summary([ms for p, ms in read_times if p == stage])
                    for stage in ("fresh", "mixed", "idle", "compact")
                },
                "reader_overall": percentile_summary([ms for _, ms in read_times]),
            }
        )
    )


def rollback_smoke():
    from core.embed import HashingEmbedder
    from core.store import Store

    embed = HashingEmbedder()
    with tempfile.TemporaryDirectory(prefix="af-merge-rollback-") as directory:
        root = Path(directory)
        with Store(root / "index.db", embed.name, embed.dim, ram_bm25=False) as store:
            conn = store.conn
            conn.execute("INSERT INTO chunks_fts(chunks_fts,rank) VALUES('automerge',0)")
            store.commit()
            for i in range(128):
                text = document(i, 0)
                raw = text.encode("utf-8")
                with store.file_savepoint():
                    fid, fresh = store.upsert_prepared_file(
                        str(root / f"doc{i}.txt"),
                        len(raw),
                        1700000000 + i,
                        hashlib.sha256(raw).digest(),
                        "text",
                        expect_new=True,
                    )
                    store.replace_chunks(fid, text, fresh=fresh, doc_date=None)
                if i % 16 == 15:
                    store.commit()
            old = fingerprint(store)
            segments = fts_state(conn)["segments"]
            with Store(
                root / "index.db", embed.name, embed.dim, readonly=True, ram_bm25=False
            ) as reader:
                reader.conn.execute("BEGIN")
                snapshot = reader.bm25("invoice", 32)
                store._begin_write()
                conn.execute("INSERT INTO chunks_fts(chunks_fts,rank) VALUES('merge',-1)")
                store.rollback()
                assert fingerprint(store) == old and fts_state(conn)["segments"] == segments
                assert reader.bm25("invoice", 32) == snapshot
                store._begin_write()
                conn.execute("INSERT INTO chunks_fts(chunks_fts,rank) VALUES('merge',-64)")
                store.commit()
                assert fingerprint(store) == old and reader.bm25("invoice", 32) == snapshot
                reader.conn.rollback()
                assert reader.bm25("invoice", 32) == snapshot
            conn.execute("INSERT INTO chunks_fts(chunks_fts,rank) VALUES('automerge',4)")
            store.commit()
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            print(
                "rollback/snapshot exact; initial", segments, "final", fts_state(conn)["segments"]
            )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", nargs=3)
    parser.add_argument("--rollback-smoke", action="store_true")
    parser.add_argument("--docs", type=int, default=10000)
    parser.add_argument("--order", default="0110")
    args = parser.parse_args()
    if args.rollback_smoke:
        rollback_smoke()
        return
    if args.arm:
        if not 128 <= args.docs <= 20000:
            raise ValueError("fixture bound 128..20000")
        arm(Path(args.arm[0]), Path(args.arm[1]), args.arm[2], args.docs)
        return
    with tempfile.TemporaryDirectory(prefix="af-fts-merge-") as tmp:
        base = Path(tmp)
        rows = []
        for i, k in enumerate(args.order):
            with tempfile.TemporaryDirectory(prefix=f"arm{i}-", dir=base) as area:
                result = subprocess.run(
                    [
                        sys.executable,
                        __file__,
                        "--arm",
                        str(Path(area) / "home"),
                        str(base / "synthetic-paths"),
                        k,
                        "--docs",
                        str(args.docs),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if result.returncode:
                    print(result.stderr, file=sys.stderr)
                    raise RuntimeError(f"synthetic arm {k} failed")
                row = json.loads(result.stdout)
                if rows:
                    assert row["fingerprint"] == rows[0]["fingerprint"], "logical index differs"
                    assert (
                        row["sizes"]["final"]["segments"] == rows[0]["sizes"]["final"]["segments"]
                    )
                print(json.dumps(row), flush=True)
                rows.append(row)
        for key in ("total_write", "total_ms", "peak_db_wal"):
            a, b = [statistics.median(r[key] for r in rows if r["mode"] == k) for k in "01"]
            print(key, a, b, 100 * (b - a) / a)
        for stage in ("fresh", "mixed", "optimize", "vacuum", "final"):
            a, b = [
                statistics.median(
                    r["records"][stage]["write_bytes"] for r in rows if r["mode"] == k
                )
                for k in "01"
            ]
            print(stage, "cumulative write", a, b, 100 * (b - a) / a)
        for metric in ("db", "fts_data_bytes"):
            a, b = [
                statistics.median(r["sizes"]["final"][metric] for r in rows if r["mode"] == k)
                for k in "01"
            ]
            print("final", metric, a, b)
        for stage in ("fresh_commits", "mixed_commits", "compact_steps"):
            a, b = [
                statistics.median(
                    r["write_latency"][stage]["p95_ms"] for r in rows if r["mode"] == k
                )
                for k in "01"
            ]
            print(stage, "writer p95", a, b)
        for stage in ("fresh", "mixed", "idle", "compact"):
            a, b = [
                statistics.median(
                    r["reader_latency"][stage]["p95_ms"] for r in rows if r["mode"] == k
                )
                for k in "01"
            ]
            print(stage, "reader p95", a, b)


if __name__ == "__main__":
    main()
