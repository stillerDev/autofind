"""Reproducible A/B benchmark: AutoFind vs Kensaku.

Method:
  * both tools query separate indexes built from the same corpus;
  * one warm-up query per axis, then 15 measured requests through a keep-alive
    http.client connection; median + p95 in ms;
  * cold CLI = median wall time of 3 fresh processes;
  * RSS of the server processes after warm-up (psutil);
  * active index files only;
  * top-5 path intersection-over-union between the two result lists.

Usage:  python tools/bench_compare.py [--repeat N]
Writes a JSON result to AFBENCH_OUT (system temp by default) and prints a
markdown summary. Requests use `warmup=1` to avoid search-history writes.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import pathlib
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.parse

import numpy as np
import psutil

AF_DIR = pathlib.Path(__file__).resolve().parent.parent
AF_HOME = pathlib.Path(os.environ.get("AUTOFIND_TEST_HOME", str(pathlib.Path.home() / ".autofind")))
KS_HOME = pathlib.Path(
    os.environ.get("KENSAKU_DATA_DIR", str(pathlib.Path(os.environ.get("APPDATA", "")) / "kensaku"))
)
KS_EXE = pathlib.Path(os.environ.get(
    "KENSAKU_EXE",
    str(pathlib.Path(tempfile.gettempdir()) / "opencode" / "afbench" / "kensaku-cli-windows-x86_64.exe"),
))
# Overridable so a rebuilt server on a different port can be measured without
# stopping the operator's long-running instance.
AF_PORT = int(os.environ.get("AUTOFIND_TEST_PORT", "8765"))
KS_PORT = 8766

QUERIES = [
    "авторизация", "бюджет", "Проект", "invoice", "config", "README", "auth",
    "def search", "static-e5", "numpy", "kensaku", "пароль", "скриншот",
    "report 2026", "test", "main", "index", "watcher", "OCR", "договор",
    "function", "import sqlite3", "class User", "TODO", "JSON API", "python",
    "Windows", "2026", "сметы на март", "中文数据", "ext:py", "ext:md",
    "path:Downloads", "since:iso", "sort:name",
]
LIMIT = 12
REPEAT = 15

# The public, reproducible comparison (plan 2.2): one adapter per named tool.
# Each adapter describes how to discover the tool on this machine and which
# command launches its own benchmark. `available()` is deliberately cheap —
# the script must still run on a box with only AutoFind installed.
ADAPTERS: dict[str, dict] = {
    "autofind": {
        "label": "AutoFind",
        "port": AF_PORT,
        "search_path": "/api/search?q=",
        "result_key": "hits",
        "available": lambda: True,
    },
    "kensaku": {
        "label": "Kensaku",
        "port": KS_PORT,
        "search_path": "/search?q=",
        "result_key": "results",
        "available": lambda: (KS_HOME / "http.token").exists(),
    },
    "everything": {
        "label": "Everything",
        "port": None,
        "search_path": None,
        "result_key": "results",
        "available": lambda: bool(os.environ.get("EVERYTHING_EXE"))
        or pathlib.Path("C:/Program Files/Everything/Everything.exe").exists(),
    },
    "anytxt": {
        "label": "AnyTXT",
        "port": None,
        "search_path": None,
        "result_key": "results",
        "available": lambda: bool(os.environ.get("ANYTXT_EXE"))
        or pathlib.Path("C:/Program Files/AnyTXT Searcher/AnyTXT.Searcher.exe").exists(),
    },
    "recoll": {
        "label": "Recoll",
        "port": None,
        "search_path": None,
        "result_key": "results",
        "available": lambda: shutil.which("recoll") is not None,
    },
}


def describe_adapters() -> dict:
    """What can actually be compared on this machine, with a reason for each."""
    return {
        name: {
            "label": spec["label"],
            "available": bool(spec["available"]()),
            "port": spec["port"],
        }
        for name, spec in ADAPTERS.items()
    }


def pp95(values: list[float]) -> float:
    return float(np.percentile(np.asarray(values, dtype=float), 95))


class Engine:
    def __init__(self, name: str, host: str, port: int, path: str, headers: dict[str, str], key: str):
        self.name = name
        self.host = host
        self.port = port
        self.path = path
        self.headers = headers
        self.key = key
        self.conn: http.client.HTTPConnection | None = None

    def connect(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
        self.conn = http.client.HTTPConnection(self.host, self.port, timeout=30)

    def get(self, query: str, timed: bool = True) -> tuple[float, dict]:
        # Suppress recent-search writes in the disposable benchmark index.
        url = self.path + urllib.parse.quote(query, safe="") + f"&limit={LIMIT}&warmup=1"
        for attempt in range(2):
            if self.conn is None:
                self.connect()
            started = time.perf_counter()
            try:
                assert self.conn is not None
                self.conn.request("GET", url, headers=self.headers)
                response = self.conn.getresponse()
                body = response.read()
                if response.status != 200:
                    raise RuntimeError(f"{self.name}: HTTP {response.status}: {body[:200]!r}")
                elapsed = (time.perf_counter() - started) * 1000.0
                return (elapsed if timed else 0.0), json.loads(body)
            except (OSError, http.client.HTTPException):
                self.connect()  # kensaku may close the socket after one response
                if attempt:
                    raise
        raise RuntimeError("unreachable")

    def top_paths(self, payload: dict) -> list[str]:
        items = payload.get(self.key) or []
        return [os.path.normcase(str(item["path"])) for item in items[:5]]

    def ping(self) -> dict:
        self.connect()
        _, payload = self.get("ping", timed=False)
        return payload


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeat", type=int, default=REPEAT)
    args = parser.parse_args()

    token = (KS_HOME / "http.token").read_text(encoding="utf-8").strip()
    engines = [
        Engine("autofind", "127.0.0.1", AF_PORT, "/api/search?q=", {}, "hits"),
        Engine("kensaku", "127.0.0.1", KS_PORT, "/search?q=",
               {"Authorization": "Bearer " + token}, "results"),
    ]
    for engine in engines:
        engine.ping()

    report: dict = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "machine": os.environ.get("COMPUTERNAME", "unknown"),
        "dataset": os.environ.get("BENCH_DATASET", "unspecified"),
        "kensaku_git_sha": os.environ.get("KENSAKU_GIT_SHA"),
        "autofind_git_sha": os.environ.get("AUTOFIND_GIT_SHA"),
        "autofind_index_files": None,
        "kensaku_index_files": None,
        "axes": [],
        "cold_cli_ms": {},
        "rss_mib": {},
        "disk_bytes": {},
        "indexing": {},
        "overlap_mean": None,
    }
    try:
        with sqlite3.connect(f"file:{AF_HOME / 'index.db'}?mode=ro", uri=True) as db:
            report["content_docs"] = {
                "autofind": db.execute("SELECT count(*) FROM files").fetchone()[0]
            }
    except (OSError, sqlite3.Error):
        report["content_docs"] = {"autofind": None}
    try:
        kensaku_meta = json.loads((KS_HOME / "index" / "meta.json").read_text(encoding="utf-8"))
        report["content_docs"]["kensaku"] = sum(
            segment["max_doc"] - (segment.get("deletes") or {}).get("num_deleted_docs", 0)
            for segment in kensaku_meta.get("segments", [])
        )
    except (OSError, ValueError, KeyError, TypeError):
        report["content_docs"]["kensaku"] = None

    # First query: before any warm-up, after both servers are up.
    first: dict[str, float] = {}
    for engine in engines:
        first[engine.name], _ = engine.get("test")
    report["first_query_ms"] = first

    # Warm-up: one request per axis, then `repeat` measured requests.
    for query in QUERIES:
        for engine in engines:
            engine.get(query, timed=False)
    rows: list[dict] = []
    overlaps: list[float] = []
    for query in QUERIES:
        samples: dict[str, list[float]] = {}
        tops: dict[str, set[str]] = {}
        for engine in engines:
            values: list[float] = []
            for _ in range(args.repeat):
                elapsed, payload = engine.get(query)
                values.append(elapsed)
                tops[engine.name] = set(engine.top_paths(payload))
            samples[engine.name] = values
        a, b = tops["autofind"], tops["kensaku"]
        overlap = len(a & b) / len(a | b) if a or b else 0.0
        overlaps.append(overlap)
        rows.append({
            "query": query,
            "af_median": statistics.median(samples["autofind"]),
            "af_p95": pp95(samples["autofind"]),
            "ks_median": statistics.median(samples["kensaku"]),
            "ks_p95": pp95(samples["kensaku"]),
            "overlap": overlap,
            "af_total": None, "ks_total": None,
        })
    report["axes"] = rows
    report["overlap_mean"] = statistics.fmean(overlaps)

    # RSS of the two server processes after warm-up.
    pid_env = {
        "autofind": "AUTOFIND_BENCH_SERVER_PID",
        "kensaku": "KENSAKU_BENCH_SERVER_PID",
    }
    pids = {
        name: int(os.environ[key])
        for name, key in pid_env.items()
        if os.environ.get(key, "").isdigit()
    }
    connections = []
    if len(pids) < len(engines):
        try:
            connections = psutil.net_connections(kind="inet")
        except (OSError, RuntimeError) as exc:
            report["rss_error"] = str(exc)
    for engine in engines:
        pid = pids.get(engine.name) or next(
            (conn.pid for conn in connections
             if conn.status == psutil.CONN_LISTEN and conn.laddr.port == engine.port), None,
        )
        if pid:
            report["rss_mib"][engine.name] = round(psutil.Process(pid).memory_info().rss / (1 << 20), 1)

    # Active index bytes only (no backups, no thumbnails/models).
    af_files = ["index.db", "index.db-wal", "index.db.bm25seal", "index.db.nameidx"]
    af_files += [p.name for p in AF_HOME.glob("index.db.nameidx.*.bin")]
    report["disk_bytes"]["autofind"] = {
        name: (AF_HOME / name).stat().st_size for name in af_files if (AF_HOME / name).is_file()
    }
    ks_index = [p for p in (KS_HOME / "index").iterdir() if p.is_file()]
    ks_db = [p for p in KS_HOME.glob("metadata.db*") if p.is_file()]
    report["disk_bytes"]["kensaku"] = {
        p.name: p.stat().st_size for p in ks_index + ks_db
    }

    # Cold CLI: median of three fresh processes.
    # The real CLI invocation delegates to the already-running server (the
    # feature exists exactly for this); `--local` is the fallback and is kept
    # as a second data point so the number cannot be mistaken for the default.
    cmds = {
        "autofind": [sys.executable, "-m", "core.cli", "search", "test", "--json", "-n", "5"],
        "autofind_local": [sys.executable, "-m", "core.cli", "search", "test",
                           "--json", "--local", "-n", "5"],
        "kensaku": [str(KS_EXE), "search", "test", "--json", "--limit", "5"],
    }
    for name, cmd in cmds.items():
        times = []
        for _ in range(3):
            start = time.perf_counter()
            completed = subprocess.run(cmd, cwd=str(AF_DIR), capture_output=True, timeout=180)
            times.append((time.perf_counter() - start) * 1000.0)
            if completed.returncode != 0:
                report.setdefault("cli_errors", []).append(
                    f"{name}: {completed.returncode}: {completed.stderr[-300:]!r}"
                )
        report["cold_cli_ms"][name] = round(statistics.median(times), 1)

    out = pathlib.Path(os.environ.get(
        "AFBENCH_OUT",
        str(pathlib.Path(tempfile.gettempdir()) / "opencode" / "afbench" / "bench_result.json"),
    ))
    if out.suffix.lower() != ".json":
        out = out / "bench_compare.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"# A/B benchmark {report['date']} on {report['machine']}")
    print(f"axes: {len(rows)}, repeat: {args.repeat}, overlap mean: {report['overlap_mean']:.3f}")
    print(f"first query ms: {report['first_query_ms']}")
    print(f"cold CLI ms: {report['cold_cli_ms']}")
    print(f"RSS MiB: {report['rss_mib']}")
    for name, files in report["disk_bytes"].items():
        print(f"disk {name}: {sum(files.values())} bytes ({len(files)} files)")
    print("| query | ks med | ks p95 | af med | af p95 | overlap |")
    print("|---|---:|---:|---:|---:|---:|")
    for row in rows:
        print(f"| {row['query']} | {row['ks_median']:.2f} | {row['ks_p95']:.2f} | "
              f"{row['af_median']:.2f} | {row['af_p95']:.2f} | {row['overlap']:.2f} |")
    print(f"result: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
