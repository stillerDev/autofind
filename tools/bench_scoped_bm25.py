"""Disposable scoped warm-BM25/FTS loopback HTTP A/B on compact synthetic indexes."""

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

SCOPE_SIZES = {"scope8": 8, "scope128": 128, "scope512": 512, "wide1024": 1024}


def report(**fields):
    print(json.dumps(fields, ensure_ascii=True), flush=True)


def tree_bytes(path):
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def bench(n, baseline=False):
    with tempfile.TemporaryDirectory(prefix="af-scope-bm25-") as directory:
        home = Path(directory)
        os.environ.update(
            AUTOFIND_HOME=str(home),
            AUTOFIND_EMBEDDER="hashing",
            AUTOFIND_NATIVE_BM25_SCORE="1",
            AUTOFIND_SCOPE_INDEX="1",
            AUTOFIND_QUERY_PLAN="0",
            AUTOFIND_NATIVE_FUZZY="1",
            AUTOFIND_DEFER_SMALL_SNIPPETS="1",
            AUTOFIND_FAST_NAME_SLICE="1",
        )
        from core import api, bm25, bm25_scoped, nameindex, store
        from core.config import IndexConfig
        from core.embed import HashingEmbedder

        config = IndexConfig(home=home)
        config.ensure_home()
        e = HashingEmbedder()
        groups = {**SCOPE_SIZES, "outside": n - sum(SCOPE_SIZES.values())}
        scoped_fids = {}
        offset = 0
        with store.Store(config.db_path, e.name, e.dim, ram_bm25=False) as w:
            for folder, chunks in groups.items():
                ids = []
                for local in range(0, chunks, 16):
                    pos = offset + local
                    texts = []
                    for i in range(pos, pos + min(16, chunks - local)):
                        text = (
                            "report отчёт 中文报告 shift_carry "
                            + "report " * (i % 4)
                            + ("invoice " if i % 5 != 0 else "invoices ")
                            + ("alpha_beta " if i % 2 else "gamma_delta ")
                            + ("raretext " if i % 173 == 0 else "")
                        )
                        texts.append(text)
                    fid = w.upsert_file(
                        f"C:/ScopedBm25Synthetic/{folder}/doc-{pos:06}.txt",
                        300 + i % 31,
                        1 + i % 9,
                        f"{pos:064x}",
                        "text",
                    )
                    w.replace_chunks(fid, texts)
                    ids.append(fid)
                scoped_fids[folder] = set(ids)
                offset += chunks
            w.commit()
        assert tree_bytes(home) < 100 * 1024 * 1024
        server, url = api.start_server(config.db_path, config, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original = bm25.InRamBM25.search
        calls = []
        native_hits = []
        original_scope = bm25_scoped.search

        def counted_scope(*args, **kwargs):
            value = original_scope(*args, **kwargs)
            native_hits.append(value is not None)
            return value

        def timed(self, *args, **kwargs):
            t = time.perf_counter()
            result = original(self, *args, **kwargs)
            scope = kwargs.get("allowed_chunks")
            calls.append(
                (len(scope) if scope is not None else -1, (time.perf_counter() - t) * 1000)
            )
            return result

        def run(q, folder=None):
            api.clear_search_cache()
            text = q if folder is None else f'{q} in:"C:/ScopedBm25Synthetic/{folder}"'
            t = time.perf_counter()
            with urlopen(
                url + "api/search?" + urlencode({"q": text, "warmup": 1, "limit": 17}), timeout=30
            ) as resp:
                payload = json.load(resp)
            ms = (time.perf_counter() - t) * 1000
            payload.pop("ms", None)
            assert "error" not in payload, payload
            return ms, payload

        cases = [
            ("report invoice", "scope8"),
            ("shift_carry report", "scope8"),
            ("report", "scope128"),
            ("report report", "scope128"),
            ("отчёт", "scope128"),
            ("中文报告", "scope128"),
            ("shift_carry report", "scope128"),
            ("alpha_beta gamma_delta", "scope128"),
            ("report invoice", "scope512"),
            ("中文报告", "scope512"),
            ("report invoice", "wide1024"),
            ("report invoice", None),
            ("raretext", "scope128"),
        ]
        index = None
        try:
            os.environ["AUTOFIND_NATIVE_BM25_SCOPE"] = "0"
            run("report", "scope8")
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                with store._BM25_LOCK:
                    index = store._BM25.get("index")
                if index is not None:
                    break
                time.sleep(0.025)
            assert type(index) is bm25.InRamBM25 and len(index.ids) == n, (index, n)
            assert tree_bytes(home) < 100 * 1024 * 1024
            report(rows=n, corpus_bytes=tree_bytes(home), ranker="warm")
            # Populate the existing NameIndex, vector and response-independent
            # caches before timing the two equivalent paths.
            for q, folder in cases:
                run(q, folder)
            with (
                patch.object(bm25.InRamBM25, "search", timed),
                patch.object(bm25_scoped, "search", counted_scope),
            ):
                for q, folder in cases:
                    expected = None
                    times = {0: [], 1: []}
                    lexical = {0: [], 1: []}
                    succeeded = 0
                    for arm in [0] * 5 if baseline else [0, 0, 1, 1, 0, 0, 1, 1, 0]:
                        os.environ["AUTOFIND_NATIVE_BM25_SCOPE"] = str(arm)
                        calls.clear()
                        native_hits.clear()
                        ms, payload = run(q, folder)
                        assert len(calls) == 1 and calls[0][0] == SCOPE_SIZES.get(folder, -1), (
                            q,
                            folder,
                            calls,
                        )
                        if expected is None:
                            expected = payload
                            continue
                        assert payload == expected, (q, folder)
                        times[arm].append(ms)
                        lexical[arm].append(calls[0][1])
                        succeeded += sum(native_hits)
                    report(
                        rows=n,
                        mode="warm",
                        q=q,
                        scope=folder,
                        http_ms={k: round(statistics.median(v), 3) for k, v in times.items() if v},
                        lexical_ms={
                            k: round(statistics.median(v), 3) for k, v in lexical.items() if v
                        },
                        native_successes=succeeded,
                    )
            # Explicitly select the same FTS path used before a warm ranker
            # exists, rather than pretending a different warmed payload is
            # the same as a cold app launch. Actual loopback API still runs.
            with patch.object(store.Store, "inram_bm25", return_value=None):
                for folder in SCOPE_SIZES:
                    expected = None
                    times = {0: [], 1: []}
                    for arm in [0] * 3 if baseline else [0, 0, 1, 1, 0]:
                        os.environ["AUTOFIND_NATIVE_BM25_SCOPE"] = str(arm)
                        ms, payload = run("report invoice", folder)
                        if expected is None:
                            expected = payload
                            continue
                        assert payload == expected, folder
                        times[arm].append(ms)
                    report(
                        rows=n,
                        mode="fts-control",
                        scope=folder,
                        http_ms={k: round(statistics.median(v), 3) for k, v in times.items() if v},
                    )
            # Direct allocation measurement on actual warm index, separate
            # from HTTP wall-time. NumPy's tracemalloc hooks count data bytes,
            # not all Rust/C allocations and not process RSS.
            with store.Store(config.db_path, e.name, e.dim, readonly=True, ram_bm25=False) as r:
                for folder, size in SCOPE_SIZES.items():
                    ids = r.scoped_chunk_ids(scoped_fids[folder])
                    assert ids is not None and len(ids) == size
                    expected = index.search(
                        "report invoice", 200, allowed_chunks=ids, allow_native=True
                    )
                    direct = {0: [], 1: []}
                    peaks = {}
                    for arm in [0] * 8 if baseline else [0, 1, 1, 0] * 3:
                        kwargs = {"allow_native_scope": True} if arm else {}
                        t = time.perf_counter()
                        got = index.search(
                            "report invoice", 200, allowed_chunks=ids, allow_native=True, **kwargs
                        )
                        direct[arm].append((time.perf_counter() - t) * 1000)
                        assert got == expected
                    for arm in (0,) if baseline else (0, 1):
                        kwargs = {"allow_native_scope": True} if arm else {}
                        tracemalloc.start()
                        got = index.search(
                            "report invoice", 200, allowed_chunks=ids, allow_native=True, **kwargs
                        )
                        _, peaks[arm] = tracemalloc.get_traced_memory()
                        tracemalloc.stop()
                        assert got == expected
                    report(
                        rows=n,
                        mode="direct",
                        scope=folder,
                        ms={k: round(statistics.median(v), 3) for k, v in direct.items() if v},
                        traced_peak_bytes=peaks,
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
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 24576
    bench(n, "baseline" in sys.argv)
