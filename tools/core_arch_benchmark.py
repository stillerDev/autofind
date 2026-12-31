"""Reproducible, disposable end-to-end benchmark for architectural changes.

Run: python tools/core_arch_benchmark.py --repo PATH --out report.json
No user index or files are read. Uses the real CLI and local HTTP entry points.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import json
import os
import pathlib
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

import psutil


def get_json(url, timeout=30):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.load(response)


def ms(start):
    return round((time.perf_counter() - start) * 1000, 3)


def distribution(samples):
    ordered = sorted(samples)
    return {
        "median_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(ordered[min(len(ordered)-1, int(len(ordered)*.95))], 3),
        "max_ms": round(ordered[-1], 3),
        "n": len(ordered),
    }


def run_cli(repo, env, *args):
    start = time.perf_counter()
    result = subprocess.run([sys.executable, "run.py", *args], cwd=repo,
                            env=env, encoding="utf-8", capture_output=True, timeout=180)
    if result.returncode:
        raise RuntimeError(result.stdout[-1000:] + result.stderr[-2000:])
    return ms(start)


def measure(repo, profile, corpus, count, flags):
    env = dict(os.environ, AUTOFIND_HOME=str(profile), PYTHONPATH=str(repo),
               PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
               AUTOFIND_NATIVE_FUZZY="1", AUTOFIND_NATIVE_HASHING="1",
               AUTOFIND_SCOPE_INDEX="1", AUTOFIND_RAM_FILTER=flags,
               AUTOFIND_VECTOR_REVISION=flags, AUTOFIND_HEADER_SLICE=flags,
               AUTOFIND_WEIGHTED_BATCHES=flags, AUTOFIND_CONTENT_RECALL="1",
               AUTOFIND_GENERATION_CLOCK=flags, AUTOFIND_QUERY_PLAN="1")
    index_args = ("index", "--workers", "2", "--no-ocr", "--embedder", "hashing", str(corpus))
    result = {"index_ms": run_cli(repo, env, *index_args),
              "unchanged_reindex_ms": run_cli(repo, env, *index_args)}
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    with (profile / "server-benchmark.log").open("wb") as log:
        proc = subprocess.Popen([sys.executable, "run.py", "--no-browser", "--port", str(port)],
                                cwd=repo, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            start = time.perf_counter()
            for _ in range(240):
                if proc.poll() is not None:
                    raise RuntimeError("Server exited")
                try:
                    if get_json(url+"/api/ready", 1).get("ready"):
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(.1)
            else:
                raise RuntimeError("Server readiness timeout")
            result["startup_ms"] = ms(start)

            def search(q, **kw):
                begin = time.perf_counter()
                query = urllib.parse.urlencode(dict(q=q, limit=30, **kw))
                response = get_json(url+"/api/search?"+query)
                return ms(begin), response

            queries = {
                "plain": "invoice",
                "typo": "invocie",
                "filtered": "invoice type:text",
                "narrow": "invoice size:>10000b",
                "name": "name:document",
                "negative": "-name:document",
                "phrase": 'content:"red apple"',
                "scoped": f'in:"{corpus / "area2"}" invoice',
                "exact": f'in:"{corpus / "area2"}" content:needlequalifier',
                "exact_negative": 'content:"red apple" -content:"red apple"',
            }
            result["queries"] = {}
            for name, q in queries.items():
                samples = []
                _, first = search(q, sort="name" if name in ("exact", "exact_negative") else "best")
                # Alternate offsets so result-cache latency is not the only figure.
                for i in range(12):
                    t, _ = search(q, offset=i*3, sort="name" if name in ("exact", "exact_negative") else "best")
                    samples.append(t)
                paths = [pathlib.Path(h["path"]).relative_to(corpus).as_posix() for h in first["hits"]]
                if name == "exact":
                    result["exact_expected"] = count//20
                    result["exact_observed"] = first["total"]
                    assert all(p.startswith("area2/") and "needle" in p for p in paths), paths
                if name == "narrow":
                    want = {p.relative_to(corpus).as_posix() for p in corpus.rglob("invoice-*.txt") if p.stat().st_size > 10000}
                    result["narrow_expected"] = len(want)
                    result["narrow_top_relevant"] = len(set(paths) & want)
                if name == "exact_negative":
                    assert first["total"] == 0
                result["queries"][name] = {**distribution(samples), "total": first["total"], "top": paths}
            # Same URL after history from a different query, then external writer.
            cache_times = []
            for _ in range(8):
                search("report")
                t, _ = search("invoice")
                cache_times.append(t)
            result["alternating_cache"] = distribution(cache_times)
            start = time.perf_counter()
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                tasks = [pool.submit(search, q, offset=i % 5) for i, q in enumerate(list(queries.values())*5)]
                times = [f.result()[0] for f in tasks]
            result["concurrent"] = {**distribution(times), "wall_ms": ms(start)}
            mem = psutil.Process(proc.pid).memory_full_info()
            result["server_rss_mib"] = round(mem.rss / 1048576, 2)
            result["server_uss_mib"] = round(mem.uss / 1048576, 2)
            with contextlib.closing(sqlite3.connect(profile / "index.db")) as db:
                result["sqlite_integrity"] = db.execute("PRAGMA quick_check").fetchone()[0]
                result["files"] = db.execute("select count(*) from files").fetchone()[0]
            assert result["sqlite_integrity"] == "ok" and result["files"] == count
        finally:
            proc.terminate()
            proc.wait(timeout=20)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=pathlib.Path, required=True)
    parser.add_argument("--out", type=pathlib.Path, required=True)
    parser.add_argument("--count", type=int, default=2400)
    parser.add_argument("--flags", choices=("0", "1"), default="1")
    args = parser.parse_args()
    if args.count % 20:
        parser.error("--count must be a multiple of 20")
    with tempfile.TemporaryDirectory(prefix="af-core-benchmark-") as tmp:
        tmp = pathlib.Path(tmp)
        corpus = tmp / "corpus"
        for i in range(4):
            (corpus / f"area{i}").mkdir(parents=True, exist_ok=True)
        for i in range(args.count):
            scope = (i // 5) % 4
            kind = i % 5
            title = ("invoice", "report", "agreement", "needle", "document")[kind]
            terms = ("invoice red apple", "report overview", "agreement green pear",
                     "needlequalifier report", "plain notes")[kind]
            repeats = 1000 if i % 47 == 0 else 8
            text = (f"{terms} synthetic document {i}. " * repeats +
                    f" unique sentence {i} end.")
            path = corpus / f"area{scope}" / f"{title}-{i:06d}.txt"
            path.write_text(text, encoding="utf-8")
        profile = tmp / "profile"
        profile.mkdir()
        result = measure(args.repo.resolve(), profile, corpus, args.count, args.flags)
    args.out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k:v for k,v in result.items() if k != "queries"}, indent=2))


if __name__ == "__main__":
    main()
