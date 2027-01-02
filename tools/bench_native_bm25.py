"""Disposable single-process direct/loopback HTTP A/B of the native lexical scorer."""

from __future__ import annotations

import json
import os
import statistics
import sys
import tempfile
import threading
import time
import tracemalloc
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def report(**fields):
    print(json.dumps(fields, ensure_ascii=True), flush=True)


def direct():
    import numpy as np

    from core import bm25, native_bm25

    assert native_bm25._compatible_arithmetic(), "native arithmetic probe refused"
    rng = np.random.default_rng(2027)
    n = 120000
    for df in (120000, 40000):
        pos = np.sort(rng.choice(n, df, replace=False)).astype(np.int32)
        lengths = rng.integers(10, 200, n).astype(np.float32)
        tfs = rng.integers(1, 21, df, dtype=np.uint16)
        index = bm25.InRamBM25(
            np.arange(n, dtype=np.int32),
            lengths,
            float(lengths.mean()),
            b"report",
            np.array([0, 6]),
            np.array([0, df]),
            pos,
            tfs,
            0,
        )
        expected = np.zeros(n, np.float32)
        index._score_index(0, expected)
        timings = {0: [], 1: []}
        for arm in [0, 1, 1, 0] * 5:
            scores = np.zeros(n, np.float32)
            t = time.perf_counter()
            index._score_index(0, scores, allow_native=bool(arm))
            timings[arm].append((time.perf_counter() - t) * 1000)
            assert np.array_equal(expected.view(np.uint32), scores.view(np.uint32))
        peaks = {}
        # Separate allocation-only measurement: not process RSS or native
        # allocator accounting. NumPy's data allocations use tracemalloc hooks.
        for arm in (0, 1):
            scores = np.zeros(n, np.float32)
            tracemalloc.start()
            index._score_index(0, scores, allow_native=bool(arm))
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            peaks[arm] = peak
        report(
            direct_rows=n,
            postings=df,
            ms={k: round(statistics.median(v), 3) for k, v in timings.items()},
            traced_scratch_bytes=peaks,
        )


def http():
    with tempfile.TemporaryDirectory(prefix="af-native-bm25-") as directory:
        home = Path(directory)
        os.environ.update(
            AUTOFIND_HOME=str(home),
            AUTOFIND_EMBEDDER="hashing",
            AUTOFIND_NATIVE_FUZZY="1",
            AUTOFIND_FAST_NAME_SLICE="1",
            AUTOFIND_DEFER_SMALL_SNIPPETS="1",
        )
        from core import api, bm25, nameindex, native_bm25, store
        from core.config import IndexConfig
        from core.embed import HashingEmbedder

        config = IndexConfig(home=home)
        config.ensure_home()
        e = HashingEmbedder()
        n = 24576
        db = config.db_path
        with store.Store(db, e.name, e.dim, ram_bm25=False) as w:
            for i in range(n):
                path = str(home / "test-corpus" / f"section-{i // 128}" / f"doc-{i}.txt")
                fid = w.upsert_file(path, 20 + i % 31, 1 + i % 9, f"{i:064x}", "text")
                text = (
                    "report отчёт 中文报告 shift_carry "
                    + "report " * (i % 4)
                    + ("invoice " if i % 5 != 0 else "invoices ")
                    + ("лишний текст " if i % 3 else "")
                    + ("raretext " if i % 173 == 0 else "")
                    + ("化学 " if i % 2 else "")
                )
                w.replace_chunks(fid, text)
            w.commit()
        server, url = api.start_server(db, config, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        scored_times = []
        calls = []
        original_score = bm25.InRamBM25._score_index
        original_native = native_bm25.score_postings

        def stage(*args, **kwargs):
            t = time.perf_counter()
            try:
                return original_score(*args, **kwargs)
            finally:
                scored_times.append((time.perf_counter() - t) * 1000)

        def counted(*args, **kwargs):
            result = original_native(*args, **kwargs)
            calls.append(result)
            return result

        def run(q, offset=0):
            api.clear_search_cache()
            start = time.perf_counter()
            with urlopen(
                url
                + "api/search?"
                + urlencode({"q": q, "offset": offset, "limit": 17, "warmup": 1}),
                timeout=30,
            ) as response:
                payload = json.load(response)
            ms = (time.perf_counter() - start) * 1000
            payload.pop("ms", None)
            assert "error" not in payload, payload
            return ms, payload

        try:
            os.environ["AUTOFIND_NATIVE_BM25_SCORE"] = "0"
            run("report")
            deadline = time.monotonic() + 15
            index = None
            while time.monotonic() < deadline:
                with store._BM25_LOCK:
                    index = store._BM25.get("index")
                if index is not None:
                    break
                time.sleep(0.05)
            assert type(index) is bm25.InRamBM25 and len(index.ids) == n
            report(http_rows=n, warm_bm25=True)
            queries = [
                ("report", 0),
                ("report invoice", 0),
                ("отчёт", 0),
                ("中文报告", 0),
                ("shift_carry report", 0),
                ("report report", 0),
                ("report invoice", 51),
                ("raretext", 0),
                ("missingword", 0),
                ("name:doc-355", 0),
            ]
            with (
                patch.object(bm25.InRamBM25, "_score_index", stage),
                patch.object(native_bm25, "score_postings", counted),
            ):
                for q, offset in queries:
                    expected = None
                    times = {0: [], 1: []}
                    scores = {0: [], 1: []}
                    successful = 0
                    for arm in (0, 0, 1, 1, 0, 0, 1, 1, 0):
                        os.environ["AUTOFIND_NATIVE_BM25_SCORE"] = str(arm)
                        calls.clear()
                        scored_times.clear()
                        ms, payload = run(q, offset)
                        assert store._BM25.get("index") is index
                        if expected is None:
                            expected = payload
                            continue
                        assert payload == expected, (q, offset)
                        times[arm].append(ms)
                        scores[arm].append(sum(scored_times))
                        successful += sum(calls)
                    report(
                        q=q,
                        offset=offset,
                        total=payload.get("total"),
                        http_ms={k: round(statistics.median(v), 3) for k, v in times.items()},
                        scoring_ms={k: round(statistics.median(v), 3) for k, v in scores.items()},
                        native_calls=successful,
                    )
        finally:
            del index
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            if api.STATE.mcp is not None:
                api.STATE.mcp.close()
                api.STATE.mcp = None
            api.close_write_store()
            api.STATE.read_stores.close_all()
            store.clear_bm25_cache()
            nameindex.NAME_CACHE.clear()


if __name__ == "__main__":
    direct()
    http()
