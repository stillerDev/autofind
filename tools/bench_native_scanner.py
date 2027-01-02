"""Synthetic Windows flat/nested scanner ABBA; no personal roots or profiles."""

from __future__ import annotations

import argparse
import dataclasses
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
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def fixture(root: Path, nested: bool, count=8192):
    root.mkdir()
    for i in range(count):
        folder = root / f"dir{i // 256:03d}" if nested else root
        folder.mkdir(exist_ok=True)
        if i % 8 == 0:
            name = f"report{i:06d}-\u6587.txt"
            payload = f"invoice needle{i:06d} sample document\n".encode() * 4
        elif i % 29 == 0:
            name = f"unknown{i:06d}.thing"
            payload = b"\0" * 100
        else:
            name = f"clip{i:06d}.mp4"
            payload = b"synthetic name-only media " * 4
        path = folder / name
        path.write_bytes(payload)
        os.utime(path, (1700000000 + i, 1700000000 + i))
    (root / ".gitignore").write_text("skip-me.txt")
    (root / "skip-me.txt").write_text("ignored sample " * 4)
    (root / "password-fixture.txt").write_text("synthetic blocked example " * 4)


def sample_tree(fn):
    proc = psutil.Process()
    stop = threading.Event()
    usage = [0, 0, 0]

    def sample():
        while not stop.is_set():
            tree = [proc, *proc.children(recursive=True)]
            rss = private = 0
            for p in tree:
                try:
                    info = p.memory_full_info()
                    rss += info.rss
                    private += info.uss
                except (psutil.Error, AttributeError):
                    pass
            usage[0] = max(usage[0], rss)
            usage[1] = max(usage[1], private)
            usage[2] = max(usage[2], len(tree))
            stop.wait(0.01)

    sampler = threading.Thread(target=sample)
    sampler.start()
    start = time.perf_counter()
    try:
        result = fn()
    finally:
        wall = time.perf_counter() - start
        stop.set()
        sampler.join()
    return result, {
        "wall_ms": wall * 1000,
        "tree_ws_mib": usage[0] / 2**20,
        "tree_uss_mib": usage[1] / 2**20,
        "processes": usage[2],
    }


def fingerprint(cfg):
    from core.embed import HashingEmbedder
    from core.search import search_page
    from core.store import Store

    embed = HashingEmbedder()
    with Store(cfg.db_path, embed.name, embed.dim, readonly=True) as store:
        sig = hashlib.sha256()
        for q in (
            "SELECT id,path,name,size,mtime,sha256,kind,doc_date,text_hash FROM files ORDER BY id",
            "SELECT hash,raw_len,block_size,offsets,data FROM file_texts ORDER BY hash",
            "SELECT * FROM chunks ORDER BY id",
            "SELECT * FROM file_vectors ORDER BY file_id",
            "SELECT * FROM symbols ORDER BY file_id,name",
            "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH 'invoice' ORDER BY rowid",
        ):
            for row in store.conn.execute(q):
                sig.update(repr(tuple(row)).encode("utf-8", "surrogatepass"))
        for q, sort in (
            ("ext:mp4", "newest"),
            ("clip000001", None),
            ("ext:txt", "newest"),
            ("content:needle000064", None),
        ):
            page = dataclasses.asdict(search_page(store, embed, q, limit=9, sort=sort, group=False))
            sig.update(repr(page).encode("utf-8", "surrogatepass"))
        return sig.hexdigest()


def arm(root, home, mode):
    if home.exists():
        raise ValueError("benchmark refuses existing profiles")
    os.environ.update(
        AUTOFIND_HOME=str(home),
        AUTOFIND_EMBEDDER="hashing",
        AUTOFIND_NATIVE_SCANNER=mode,
        AUTOFIND_NATIVE_HASHING="1",
        AUTOFIND_RAW_NEW_PATH="1",
        AUTOFIND_RAM_BM25="0",
    )
    from core import api, native_scanner, scanner
    from core.config import IndexConfig

    cfg = IndexConfig(home=home, extract_workers=1, ocr_enabled=False)
    cfg.ensure_home()
    attempts, completed, accepted = 0, 0, 0
    real = native_scanner.list_directory
    compare = native_scanner.NativeDirectory.matches_prefix

    def track(path, checkpoint=None):
        nonlocal attempts, completed
        attempts += 1
        listing = real(path, checkpoint)
        completed += int(listing is not None)
        return listing

    def prefix(self, listing, checkpoint):
        nonlocal accepted
        ok = compare(self, listing, checkpoint)
        accepted += int(ok)
        return ok

    native_scanner.list_directory = track
    native_scanner.NativeDirectory.matches_prefix = prefix

    def scan():
        return sum(
            1 for _ in scanner.iter_entries([root], defer_unknown=True, checkpoint=lambda: None)
        )

    count, walk = sample_tree(scan)
    # A separate tracing pass measures Python allocations, NOT wall speed.
    # The actual working-set measurement includes native Rust buffers too.
    tracemalloc.start()
    assert scan() == count
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    notices, errors = [], []
    manifest = hashlib.sha256()
    for entry in scanner.iter_entries(
        [root], skipped=notices, scan_errors=errors, defer_unknown=True, checkpoint=lambda: None
    ):
        manifest.update(
            repr((entry.path, entry.kind, entry.size, entry.mtime.hex())).encode(
                "utf-8", "surrogatepass"
            )
        )
    manifest.update(repr((notices, errors)).encode("utf-8", "surrogatepass"))
    assert not errors

    def index():
        job = api.IndexJob(lambda: False)
        assert job.start([str(root)], cfg, cfg.db_path, True)
        job.thread.join()
        snap = job.snapshot()
        assert not snap["running"] and not snap["error"] and snap["result"], snap
        return snap["result"]

    stats, first = sample_tree(index)
    assert stats["indexed"] == count and stats["sensitive"] == 1 and not stats["failed"], stats
    sig = fingerprint(cfg)
    # No-op pass verifies the scanner metadata does not cause re-indexing.
    repeated, noop = sample_tree(index)
    assert repeated["indexed"] == 0 and repeated["skipped"] == count and not repeated["failed"]
    assert fingerprint(cfg) == sig
    print(
        json.dumps(
            {
                "mode": mode,
                "walk": walk,
                "python_peak_mib": peak / 2**20,
                "first": first,
                "noop": noop,
                "stats": stats,
                "manifest": manifest.hexdigest(),
                "fingerprint": sig,
                "attempts": attempts,
                "completed": completed,
                "accepted": accepted,
            }
        )
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", nargs=3)
    parser.add_argument("--nested", action="store_true")
    parser.add_argument("--order", default="01100110")
    args = parser.parse_args()
    if args.arm:
        arm(Path(args.arm[0]), Path(args.arm[1]), args.arm[2])
        return
    with tempfile.TemporaryDirectory(prefix="af-native-scanner-") as tmp:
        base = Path(tmp)
        root = base / "corpus"
        fixture(root, args.nested)
        rows = []
        for i, k in enumerate(args.order):
            result = subprocess.run(
                [sys.executable, __file__, "--arm", str(root), str(base / f"home{i}"), k],
                capture_output=True,
                text=True,
                check=True,
            )
            row = json.loads(result.stdout)
            if rows:
                assert row["manifest"] == rows[0]["manifest"], "ordered scan differs"
                assert row["fingerprint"] == rows[0]["fingerprint"], "index/query payload differs"
            print(json.dumps(row), flush=True)
            rows.append(row)
        for stage in ("walk", "first", "noop"):
            for metric in ("wall_ms", "tree_ws_mib", "tree_uss_mib"):
                a, b = [
                    statistics.median(r[stage][metric] for r in rows if r["mode"] == k)
                    for k in "01"
                ]
                print(stage, metric, a, b, 100 * (b - a) / a)
        a, b = [
            statistics.median(r["python_peak_mib"] for r in rows if r["mode"] == k) for k in "01"
        ]
        print("walk python_peak_mib", a, b, 100 * (b - a) / a)


if __name__ == "__main__":
    main()
