"""Disposable direct / actual HTTP ABBA for the optional fused fuzzy mask."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import urllib.parse
import urllib.request
from importlib import import_module
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

QUERIES = ("rpt", "e", "abc", "qqxz", "zzzzzzq", "\u0434\u043a\u043c")
REQUESTS = [(q, None) for q in QUERIES] + [("rpt", r"C:\Synthetic-W128\area2")]


def name(i):
    if i < 12:
        return f"rpt_special_{i:06}.txt"
    if i < 42:
        return f"q_q_x_z_unique_{i:06}.md"
    if i % 5 == 0:
        return f"annual_report_data_{i:06}.txt"
    if i % 5 == 1:
        return f"r_e_p_o_r_t_a_b_c_{i:06}.txt"
    if i % 5 == 2:
        return f"\u0434\u043e\u043a\u0443\u043c\u0435\u043d\u0442_r_e_p_o_r_t_{i:06}.md"
    if i % 5 == 3:
        return f"abc_project_review_{i:06}.txt"
    return f"ordinary_budget_analysis_{i:06}.txt"


def seed(home, rows):
    os.environ.update(AUTOFIND_HOME=str(home), AUTOFIND_MODELS_DIR=str(home / "models"))
    from core.embed import HashingEmbedder
    from core.store import Store, char_mask

    encoder = HashingEmbedder()
    with Store(home / "index.db", encoder.name, encoder.dim) as store:
        store.conn.executemany(
            "insert into dirs(dir_id,path) values(?,?)",
            [(i + 1, rf"C:\Synthetic-W128\area{i}") for i in range(8)],
        )

        def tuples():
            for i in range(rows):
                leaf = name(i)
                yield (
                    i % 8 + 1,
                    leaf,
                    char_mask(leaf),
                    100 + i % 31,
                    1262304000 + i,
                    b"",
                    "text",
                    1262304000,
                )

        store.conn.executemany(
            "insert into file_rows(dir_id,name,char_mask,size,mtime,sha256,kind,indexed_at) values(?,?,?,?,?,?,?,?)",
            tuples(),
        )
        store.commit()
        store.conn.execute("pragma wal_checkpoint(TRUNCATE)").fetchall()
        assert store.conn.execute("select count(*) from file_rows").fetchone()[0] == rows
        assert store.conn.execute("pragma quick_check").fetchone()[0] == "ok"


def rss_sample(proc, func):
    last = proc.memory_info().rss
    peak = [last]
    stop = threading.Event()

    def sample():
        while not stop.is_set():
            peak[0] = max(peak[0], proc.memory_info().rss)
            stop.wait(0.001)

    thread = threading.Thread(target=sample)
    thread.start()
    try:
        result = func()
        peak[0] = max(peak[0], proc.memory_info().rss)
    finally:
        stop.set()
        thread.join()
    return result, [last, peak[0], proc.memory_info().rss]


def measured(fn, repeats):
    elapsed = []
    result = None
    for _ in range(repeats):
        start = time.perf_counter_ns()
        result = fn()
        elapsed.append((time.perf_counter_ns() - start) / 1e6)
    return result, [statistics.median(elapsed), min(elapsed), max(elapsed)]


def digest(value):
    return hashlib.sha256(repr(value).encode("utf-8")).hexdigest()


def arm(home, mode, repeats):
    os.environ.update(
        AUTOFIND_HOME=str(home),
        AUTOFIND_MODELS_DIR=str(home / "models"),
        AUTOFIND_NATIVE_FUZZY="1",
        AUTOFIND_FUSED_FUZZY_MASK=mode,
    )
    import_module("core")
    from core import api, nameindex, native_fuzzy
    from core.config import IndexConfig
    from core.embed import HashingEmbedder
    from core.store import Store

    assert native_fuzzy._load_rank() is not None
    if mode == "1":
        assert native_fuzzy._load_mask_rank() is not None
    config = IndexConfig(home=home)
    encoder = HashingEmbedder()
    proc = psutil.Process()
    out = {"mode": mode, "direct": {}, "aligned": {}, "http": {}}
    with Store(home / "index.db", encoder.name, encoder.dim, readonly=True) as db:
        idx = nameindex.load(db)
        direct = []
        for q in QUERIES:
            literal = idx._literal(q, 30) if len(q) >= 2 else []
            skip = {p for p, _ in literal}
            need = 30 - len(literal)
            if need > 0:
                direct.append((q, skip, need))
        for q, skip, need in direct:

            def fn(q=q, skip=skip, need=need):
                return idx._subsequence(q, need, skip)

            fn()
            (result, times), rss = rss_sample(proc, lambda fn=fn: measured(fn, repeats * 3))
            tracemalloc.start()
            traced = fn()
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            assert result == traced
            count = len(idx._candidates(q))
            out["direct"][q] = {
                "ms": times,
                "rss": rss,
                "peak_traced": peak,
                "fingerprint": digest(result),
                "mask_survivors": count,
                "skip": len(skip),
                "returned": len(result),
            }
        out["mapped_alignment"] = {
            field: bool(getattr(idx, field).flags.aligned)
            for field in ("offsets", "name_chars", "name_len", "masks")
        }
        # Aligned-control nomination isolates fusion overhead from the gain
        # of enabling the existing score algorithm on a real packed mmap.
        # Setup copies are outside measured sections and are never retained
        # by the actual feature/HTTP path.
        import numpy as np

        fields = ("offsets", "name_chars", "name_len", "masks")
        original = {field: getattr(idx, field) for field in fields}
        try:
            for field, array in original.items():
                setattr(idx, field, np.array(array, copy=True))
            for q, skip, need in direct:
                if not q.isascii():
                    continue

                def fn(q=q, skip=skip, need=need):
                    return idx._subsequence(q, need, skip)

                expected = fn()
                (result, times), rss = rss_sample(proc, lambda fn=fn: measured(fn, repeats * 3))
                tracemalloc.start()
                traced = fn()
                _, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                assert result == expected == traced
                out["aligned"][q] = {
                    "ms": times,
                    "rss": rss,
                    "peak_traced": peak,
                    "fingerprint": digest(result),
                }
        finally:
            for field, array in original.items():
                setattr(idx, field, array)
        # Keep same resident index for HTTP measurement; server read store
        # may reuse it or open a generation-matched sidecar.
        server, base = api.start_server(config.db_path, config, port=0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        hits = [0, 0]
        real_fused = native_fuzzy.rank_masked

        def count_fused(*args, **kwargs):
            hits[0] += 1
            r = real_fused(*args, **kwargs)
            hits[1] += r is not None
            return r

        native_fuzzy.rank_masked = count_fused
        nonce = [0]

        def request(q, folder):
            nonce[0] += 1
            params = {"q": q, "limit": 30, "warmup": 1, "nonce": nonce[0]}
            if folder:
                params["folder"] = folder
            with urllib.request.urlopen(
                base + "api/search?" + urllib.parse.urlencode(params), timeout=15
            ) as response:
                payload = json.load(response)
            payload.pop("ms", None)
            return payload

        try:
            for q, folder in REQUESTS:
                request(q, folder)
            for q, folder in REQUESTS:

                def fn(q=q, folder=folder):
                    return request(q, folder)

                before = hits.copy()
                (response, times), rss = rss_sample(proc, lambda fn=fn: measured(fn, repeats))
                out["http"][q + ("|scope" if folder else "")] = {
                    "ms": times,
                    "rss": rss,
                    "fingerprint": digest(response),
                    "fused_calls": hits[0] - before[0],
                    "fused_success": hits[1] - before[1],
                    "total": response.get("total"),
                    "returned": len(response.get("hits", [])),
                }
            if mode == "1":
                assert any(v["fused_success"] for v in out["http"].values()), out["http"]
        finally:
            native_fuzzy.rank_masked = real_fused
            server.shutdown()
            server.server_close()
            worker.join()
    print(json.dumps(out, ensure_ascii=True))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", nargs=2)
    parser.add_argument("--rows", type=int, default=100000)
    parser.add_argument("--repeats", type=int, default=8)
    parser.add_argument("--order", default="0110")
    args = parser.parse_args()
    if args.arm:
        home = Path(args.arm[0])
        if not (home / ".synthetic-fixture").is_file() or not home.name.startswith(
            "af-w128-fuzzy-"
        ):
            raise RuntimeError("benchmark refuses existing non-fixture profile")
        arm(home, args.arm[1], args.repeats)
        return
    if not 1000 <= args.rows <= 200000:
        raise ValueError("fixture limited to 200k synthetic metadata rows")
    with tempfile.TemporaryDirectory(prefix="af-w128-fuzzy-") as tmp:
        home = Path(tmp)
        (home / ".synthetic-fixture").write_text("metadata only", "ascii")
        seed(home, args.rows)
        print(
            json.dumps({"rows": args.rows, "db_bytes": (home / "index.db").stat().st_size}),
            flush=True,
        )
        expected = None
        for mode in args.order:
            env = os.environ.copy()
            env.update(
                AUTOFIND_HOME=str(home),
                AUTOFIND_MODELS_DIR=str(home / "models"),
                AUTOFIND_NATIVE_FUZZY="1",
                AUTOFIND_FUSED_FUZZY_MASK=mode,
                PYTHONIOENCODING="utf-8",
            )
            cmd = [
                sys.executable,
                __file__,
                "--arm",
                str(home),
                mode,
                "--repeats",
                str(args.repeats),
            ]
            result = subprocess.run(
                cmd,
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=120,
            )
            if result.returncode:
                raise RuntimeError(result.stdout + "\n" + result.stderr)
            row = json.loads(result.stdout)
            print(json.dumps(row, ensure_ascii=True), flush=True)
            facts = {
                kind: {q: v["fingerprint"] for q, v in row[kind].items()}
                for kind in ("direct", "aligned", "http")
            }
            if expected is not None and facts != expected:
                raise RuntimeError("search response parity mismatch")
            expected = facts
        size = sum(p.stat().st_size for p in home.rglob("*") if p.is_file())
        print(json.dumps({"fixture_bytes": size, "exact": True}))


if __name__ == "__main__":
    main()
