"""A/B startup integrity sample, using only a temporary synthetic SQLite corpus.

Each arm runs in a fresh child process; seeded random scores pick precisely the
same rows in both arms. Includes the unchanged full structural integrity checks
so results reflect the real startup doctor workload, not just its hash loop.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def seed_index(db: Path, count: int, kib: int) -> None:
    from core.embed import HashingEmbedder
    from core.store import Store
    from core.store_text_codec import pack_text

    rng = random.Random(1601)
    rows = []
    for _ in range(count):
        raw = rng.randbytes(kib * 1024 * 4 // 5)
        rows.append(pack_text(base64.b85encode(raw).decode("ascii")))
    # Physical rowid order matches the covering PK-index traversal. The
    # seeded random-score stream therefore assigns identical scores to rows
    # even though the plans differ, and the child verifies that parity.
    rows.sort(key=lambda r: r[0])
    embed = HashingEmbedder()
    with Store(db, embed.name, embed.dim, ram_bm25=False) as store:
        store.conn.executemany("INSERT INTO file_texts VALUES(?,?,?,?,?)", rows)
        directory = store.conn.execute(
            "INSERT INTO dirs(path) VALUES(?)", (str(db.parent / "virtual"),),
        ).lastrowid
        for i, row in enumerate(rows, 1):
            store.conn.execute(
                "INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at,text_hash) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (i, directory, f"doc{i}.txt", row[1], 0, row[0], "text", 0, row[0]),
            )
            store.conn.execute(
                "INSERT INTO chunks(id,file_id,ord,start,len) VALUES(?,?,?,?,?)",
                (i, i, 0, 0, min(1200, row[1])),
            )
        store.commit()


def original_sample(conn, sample, problems):
    from core import store, vault

    rows = conn.execute(
        "SELECT hash, raw_len, block_size, offsets, data FROM file_texts "
        "ORDER BY RANDOM() LIMIT ?", (sample,)
    ).fetchall()
    verified = 0
    for row in rows:
        if vault.Vault.is_sealed(row["data"]):
            continue
        text = store._row_slice(row, 0, int(row["raw_len"]))
        if not text:
            problems.append(f"stored text for {bytes(row['hash'])[:12].hex()}… cannot be inflated")
            break
        if hashlib.sha256(text.encode("utf-8")).digest() != row["hash"]:
            problems.append(f"stored text no longer matches its hash {bytes(row['hash'])[:12].hex()}…")
            break
        verified += 1
    return verified


def child(db: Path, mode: str, seed: int, sample: int) -> None:
    import psutil

    from core import doctor, store

    factory = doctor.Store
    rng = random.Random(seed)
    trace = []
    original_slice = store._row_slice

    def open_store(*args, **kwargs):
        opened = factory(*args, **kwargs)
        opened.conn.create_function("random", 0, lambda: rng.getrandbits(63))
        return opened

    def record(row, *args, **kwargs):
        trace.append(bytes(row["hash"]).hex())
        return original_slice(row, *args, **kwargs)

    doctor.Store = open_store
    store._row_slice = record
    if mode == "old":
        doctor._verify_text_sample = original_sample

    # Load the same small text embedder first; avoid the user's model dirs.
    os.environ["AUTOFIND_EMBEDDER"] = "hashing"
    model_dir = db.parent / "models"
    doctor.get_embedder("hashing", model_dir)
    store.clear_text_caches()
    proc = psutil.Process()
    initial = proc.memory_info()
    started = time.perf_counter()
    report = doctor.self_test(db, sample=sample, model_dir=model_dir)
    elapsed = time.perf_counter() - started
    after = proc.memory_info()
    report.pop("path", None)
    if not hasattr(after, "peak_wset"):
        raise RuntimeError("Run this Windows RSS benchmark on the target Windows machine")
    print(json.dumps({
        "mode": mode, "seed": seed, "sec": elapsed, "report": report, "trace": trace,
        "initial_rss": initial.rss, "initial_peak": initial.peak_wset,
        "peak_rss": after.peak_wset, "end_rss": after.rss,
        "cached_blocks": len(store._BLOCK_CACHE),
    }))


def parent(count: int, kib: int, sample: int) -> None:
    with tempfile.TemporaryDirectory(prefix="af-doctor-sample-") as tmp:
        db = Path(tmp) / "index.db"
        seed_index(db, count, kib)
        print(f"synthetic rows={count} text KiB/row={kib} sqlite bytes={db.stat().st_size}", flush=True)
        arms = {"old": [], "new": []}
        paired = {}
        for mode, seed in (("old", 101), ("new", 101), ("new", 102), ("old", 102),
                           ("old", 103), ("new", 103)):
            response = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--child", str(db),
                 "--mode", mode, "--seed", str(seed), "--sample", str(sample)],
                check=True, text=True, capture_output=True,
            )
            result = json.loads(response.stdout)
            assert result["report"]["ok"] and result["report"]["checks"]["hashes_verified"] == sample
            reference = (result.pop("trace"), result.pop("report"))
            if seed in paired:
                assert reference == paired[seed], "different sampled rows or diagnostics"
            else:
                paired[seed] = reference
            arms[mode].append(result)
            print(json.dumps(result), flush=True)
        for mode, results in arms.items():
            summary = {
                "seconds": statistics.median(r["sec"] for r in results),
                "peak_mib": statistics.median(r["peak_rss"] for r in results) / 2**20,
                "peak_growth_mib": statistics.median(r["peak_rss"] - r["initial_rss"] for r in results) / 2**20,
                "end_mib": statistics.median(r["end_rss"] for r in results) / 2**20,
                "cached_blocks": statistics.median(r["cached_blocks"] for r in results),
            }
            print(mode, json.dumps(summary), flush=True)
        print("Exact sampled rows and diagnostic parity: 3/3", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=48)
    parser.add_argument("--kib", type=int, default=512)
    parser.add_argument("--sample", type=int, default=20)
    parser.add_argument("--child", type=Path)
    parser.add_argument("--mode", choices=("old", "new"), default="new")
    parser.add_argument("--seed", type=int, default=101)
    args = parser.parse_args()
    if args.child:
        child(args.child, args.mode, args.seed, args.sample)
    else:
        if not 0 < args.sample <= args.files or args.kib <= 0:
            parser.error("require 0 < sample <= files and positive kib")
        parent(args.files, args.kib, args.sample)


if __name__ == "__main__":
    main()
