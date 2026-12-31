"""100 distinct A/B latency probes: AutoFind vs a Kensaku HTTP server.

Both servers must already be running. Read-only GETs, no index is modified.

Usage:  python tools/bench100.py [--repeat N] [--limit N] [--cache-mode warm|miss]
Writes bench100-<mode>.json and .md under --out (or local-reports by default).
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import pathlib
import platform
import statistics
import time
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "local-reports"
AF_PORT = int(os.environ.get("AUTOFIND_TEST_PORT", "8765"))
KS_PORT = int(os.environ.get("KENSAKU_TEST_PORT", "8766"))
KS_HOME = pathlib.Path(os.environ.get(
    "KENSAKU_DATA_DIR", str(pathlib.Path(os.environ.get("APPDATA", "")) / "kensaku")
))
KS_GIT_SHA = os.environ.get("KENSAKU_GIT_SHA", "unknown")

# 100 unique probes: plain words, Cyrillic, phrases, engine directives and edge
# cases. The same string goes to both engines; no query is repeated.
QUERIES = [
    # 25 single Latin terms
    "auth", "config", "invoice", "report", "readme", "python", "javascript",
    "sqlite", "browser", "windows", "linux", "docker", "github", "october",
    "summary", "budget", "contract", "design", "image", "screenshot",
    "search", "index", "watcher", "vector", "benchmark",
    # 20 Cyrillic terms
    "авторизация", "бюджет", "проект", "пароль", "скриншот", "договор",
    "смета", "март", "отчет", "аналитика", "база данных", "поиск",
    "индекс", "архив", "документ", "таблица", "заполнить", "ошибка",
    "доступ", "настройки",
    # 20 phrases from code and product vocabulary
    "def search", "class User", "import sqlite3", "JSON API", "REST endpoint",
    "report 2026", "test run", "code review", "unit test", "token auth",
    "user profile", "data export", "file index", "OCR text",
    "semantic search", "quick filter", "dark theme", "window mode",
    "hotkey change", "release notes",
    # 15 directives both engines understand
    "ext:py", "ext:md", "ext:json", "ext:txt", "ext:png", "ext:rs",
    "ext:html", "ext:exe", "path:Downloads", "path:Documents",
    "path:Desktop", "since:7d", "since:30d", "since:1h", "sort:name",
    # 20 mixed and edge probes
    "static-e5", "numpy", "kensaku", "autofind", "2026", "12345",
    "API v2", "TODO", "FIXME", "WIP", "中文数据", "日本語", "UPPERCASE",
    "mixedCase", "a.b.c", "C:\\Users", "~temp~", "file_name_2026",
    "long phrase with many words", "xor",
]

assert len(QUERIES) == 100, len(QUERIES)
assert len(set(QUERIES)) == 100, "queries must be unique"


def verdict(af_ms: float, ks_ms: float) -> tuple[str, str, float]:
    winner = "autofind" if af_ms <= ks_ms else "kensaku"
    name = "AutoFind" if winner == "autofind" else "Kensaku"
    ratio = (ks_ms / af_ms) if winner == "autofind" else (af_ms / ks_ms)
    return winner, f"{name} {ratio:.1f}×", ratio


class Engine:
    def __init__(self, name: str, port: int, path: str, headers: dict[str, str], key: str):
        self.name = name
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
        self.conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)

    def get(
        self,
        query: str,
        limit: int,
        timed: bool = True,
        cache_bust: str | None = None,
    ) -> tuple[float, dict]:
        url = self.path + urllib.parse.quote(query, safe="") + f"&limit={limit}"
        # Suppress recent-search writes in the disposable benchmark index.
        url += "&warmup=1"
        if cache_bust is not None:
            # AutoFind keys its response cache from the full query string.
            # The unknown nonce changes only that key and is ignored by both
            # searchers, so the query itself remains byte-for-byte identical.
            url += "&benchmark_nonce=" + urllib.parse.quote(cache_bust, safe="")
        for attempt in range(2):
            if self.conn is None:
                self.connect()
            started = time.perf_counter()
            try:
                assert self.conn is not None
                self.conn.request("GET", url, headers=self.headers)
                response = self.conn.getresponse()
                body = response.read()
                elapsed = (time.perf_counter() - started) * 1000.0
                if response.status != 200:
                    raise RuntimeError(f"{self.name}: HTTP {response.status}: {body[:160]!r}")
                return (elapsed if timed else 0.0), json.loads(body)
            except (OSError, http.client.HTTPException):
                self.connect()
                if attempt:
                    raise
        raise RuntimeError("unreachable")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeat", type=int, default=7)
    parser.add_argument("--limit", type=int, default=12)
    parser.add_argument("--cache-mode", choices=("warm", "miss"), default="warm")
    parser.add_argument("--dataset", default=os.environ.get("BENCH_DATASET", "unspecified"))
    parser.add_argument("--out", type=pathlib.Path,
                        default=pathlib.Path(os.environ.get("AUTOFIND_BENCH_OUT", str(OUT_DIR))))
    args = parser.parse_args()
    assert len(QUERIES) == 100

    token = (KS_HOME / "http.token").read_text(encoding="utf-8").strip()
    engines = [
        Engine("autofind", AF_PORT, "/api/search?q=", {}, "hits"),
        Engine("kensaku", KS_PORT, "/search?q=", {"Authorization": "Bearer " + token}, "results"),
    ]

    for engine in engines:
        engine.connect()

    rows = []
    for index, query in enumerate(QUERIES, 1):
        samples: dict[str, list[float]] = {}
        for engine in engines:
            if args.cache_mode == "warm":
                # Warm this probe immediately before measuring it. AutoFind's
                # query cache holds 48 entries, so warming all 100 first would
                # evict early probes and measure cache misses instead.
                engine.get(query, args.limit, timed=False)
            values = []
            for sample in range(args.repeat):
                nonce = None
                if args.cache_mode == "miss":
                    nonce = f"{index}-{sample}-{time.perf_counter_ns()}"
                elapsed, _ = engine.get(query, args.limit, cache_bust=nonce)
                values.append(elapsed)
            samples[engine.name] = values
        af = statistics.median(samples["autofind"])
        ks = statistics.median(samples["kensaku"])
        winner, label, ratio = verdict(af, ks)
        rows.append({
            "n": index,
            "query": query,
            "af_ms": round(af, 2),
            "ks_ms": round(ks, 2),
            "winner": winner,
            "label": label,
            "ratio": round(ratio, 1),
        })

    groups = {
        "Latin terms": rows[:25],
        "Cyrillic terms": rows[25:45],
        "Phrases": rows[45:65],
        "Query operators": rows[65:80],
        "Mixed and edge cases": rows[80:],
    }
    group_stats = {
        name: {
            "queries": len(group),
            "autofind_median_ms": round(statistics.median(r["af_ms"] for r in group), 2),
            "kensaku_median_ms": round(statistics.median(r["ks_ms"] for r in group), 2),
            "autofind_wins": sum(r["winner"] == "autofind" for r in group),
            "kensaku_wins": sum(r["winner"] == "kensaku" for r in group),
        }
        for name, group in groups.items()
    }

    wins = sum(row["winner"] == "autofind" for row in rows)
    ratios = [row["ratio"] for row in rows]
    report = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "machine": os.environ.get("COMPUTERNAME", "unknown"),
        "platform": platform.platform(),
        "dataset": args.dataset,
        "autofind_git_sha": os.environ.get("AUTOFIND_GIT_SHA"),
        "kensaku_git_sha": KS_GIT_SHA,
        "cache_mode": args.cache_mode,
        "repeat": args.repeat,
        "limit": args.limit,
        "tests": len(rows),
        "autofind_wins": wins,
        "kensaku_wins": len(rows) - wins,
        "median_ratio": round(statistics.median(ratios), 1),
        "groups": group_stats,
        "rows": rows,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    stem = f"bench100-{args.cache_mode}"
    (args.out / f"{stem}.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines = [
        f"# AutoFind vs Kensaku — 100 {args.cache_mode} latency probes",
        "",
        f"Date: {report['date']}. Kensaku source SHA: {KS_GIT_SHA}. "
        f"AutoFind source SHA: {report['autofind_git_sha']}; machine: {report['machine']} "
        f"({report['platform']}); dataset: {report['dataset']}.",
        "",
        f"Method: {args.repeat} measured HTTP round trips per engine per probe ({args.cache_mode} cache mode), "
        f"median in milliseconds, limit {args.limit}. Same corpus and same query string for both engines.",
        f"Result: AutoFind won {wins}/100, Kensaku {len(rows) - wins}/100; "
        f"median advantage {report['median_ratio']:.1f}x.",
        "",
        "## Query groups (median HTTP round trip)",
        "",
        "| Group | Queries | AutoFind (ms) | Kensaku (ms) | Wins AutoFind/Kensaku |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, stats in group_stats.items():
        lines.append(
            f"| {name} | {stats['queries']} | {stats['autofind_median_ms']:.2f} | "
            f"{stats['kensaku_median_ms']:.2f} | {stats['autofind_wins']}/{stats['kensaku_wins']} |"
        )
    lines += [
        "",
        "| Тест | AutoFind (мс) | Kensaku (мс) | Победитель и на сколько |",
        "|---|---:|---:|---|",
    ]
    for row in rows:
        lines.append(
            f"| {row['n']:03d}. {row['query']} | {row['af_ms']:.2f} | {row['ks_ms']:.2f} | "
            f"{row['label']} |"
        )
    (args.out / f"{stem}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:9]))
    print(f"rows: {len(rows)}; files: {args.out / f'{stem}.md'}, {args.out / f'{stem}.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
