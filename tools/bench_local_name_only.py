"""Generated-file ABBA for the optional name-only local batch route on Windows."""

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
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def contents(i: int, kind: str) -> bytes:
    if kind == "text":
        return f"invoice record needle{i:06d} unique document payload\n".encode() * 15
    # Name-only is an existing policy, not an actual multimedia decoder test.
    return b"S" * (64 + i % 200)


def sources(root: Path, mixed: bool):
    for i in range(4096):
        sub = root / f"dir{i // 128:03d}"
        yield sub / f"media{i:06d}.mp4", i, "other"
    for i in range(1024 if mixed else 0):
        sub = root / f"dir{i // 32:03d}"
        yield sub / f"report{i:06d}.txt", 4096 + i, "text"


def prepare(root: Path, mixed: bool):
    for path, i, kind in sources(root, mixed):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents(i, kind))
        stamp = 1_700_000_000 + i
        os.utime(path, (stamp, stamp))
    guarded = root / "example-password-history.txt"
    guarded.write_text("synthetic blocked privacy fixture " * 3, encoding="utf-8")


def modify(root: Path, mixed: bool, restore=False):
    for path, i, kind in sources(root, mixed):
        if i % 16:
            continue
        content = contents(i, kind)
        path.write_bytes(content if restore else content + b" revised")
        stamp = 1_700_000_000 + i + (0 if restore else 20000)
        os.utime(path, (stamp, stamp))


def fingerprint(cfg):
    from core.embed import HashingEmbedder
    from core.search import search_page
    from core.store import Store

    embed = HashingEmbedder()
    with Store(cfg.db_path, embed.name, embed.dim, readonly=True) as store:
        queries = [
            "SELECT path,name,size,mtime,sha256,kind,doc_date,text_hash FROM files ORDER BY path",
            "SELECT hash,raw_len,block_size,offsets,data FROM file_texts ORDER BY hash",
            "SELECT f.path,c.ord,c.start,c.len FROM chunks c JOIN files f ON f.id=c.file_id ORDER BY 1,2",
            "SELECT f.path,v.dim,v.bits FROM file_vectors v JOIN files f ON f.id=v.file_id ORDER BY 1",
            "SELECT f.path,s.name,s.kind,s.line FROM symbols s JOIN files f ON f.id=s.file_id ORDER BY 1,2,3,4",
            "SELECT f.path,c.ord FROM chunks_fts JOIN chunks c ON c.id=chunks_fts.rowid "
            "JOIN files f ON f.id=c.file_id WHERE chunks_fts MATCH 'invoice' ORDER BY 1,2",
        ]
        rows = [[tuple(x) for x in store.conn.execute(q)] for q in queries]
        ids = dict(store.conn.execute("SELECT id,path FROM files"))
        for q, sort in (
            ("ext:mp4", "newest"),
            ("media000016", None),
            ("ext:txt", "newest"),
            ("content:needle004192", None),
        ):
            page = dataclasses.asdict(search_page(store, embed, q, limit=9, sort=sort, group=False))
            # The worker completion order can already differ between fresh
            # stores in the baseline. Map *only* arbitrary fresh row IDs;
            # exact ranking scores, snippets, paths, facets and order remain.
            for hit in page["hits"]:
                hit["file_id"] = ids[hit["file_id"]]
                hit["group_members"] = tuple(ids[i] for i in hit["group_members"])
            rows.append(page)
        details = {
            "sections": [hashlib.sha256(repr(row).encode()).hexdigest() for row in rows],
            "queries": rows[len(queries) :],
        }
        return hashlib.sha256(repr(rows).encode()).hexdigest(), ids, details


def measured_job(cfg, root):
    from core.api import IndexJob

    checks = 0

    def poll():
        nonlocal checks
        checks += 1
        return False

    proc = psutil.Process()
    stop = threading.Event()
    usage = [0, 0]

    def sample():
        while not stop.is_set():
            tree = [proc, *proc.children(recursive=True)]
            rss = 0
            for process in tree:
                try:
                    rss += process.memory_info().rss
                except psutil.Error:
                    pass
            usage[0] = max(usage[0], rss)
            usage[1] = max(usage[1], len(tree))
            stop.wait(0.01)

    job = IndexJob(poll)
    sampler = threading.Thread(target=sample)
    sampler.start()
    start = time.perf_counter()
    try:
        assert job.start([str(root)], cfg, cfg.db_path, True)
        job.thread.join()
    finally:
        wall = time.perf_counter() - start
        stop.set()
        sampler.join()
    snap = job.snapshot()
    assert not snap["running"] and not snap["error"] and snap["result"], snap
    stats = snap["result"]
    assert stats["failed"] == 0 and checks > 0
    return {
        "wall": wall,
        "peak_mib": usage[0] / 2**20,
        "processes": usage[1],
        "cancel_polls": checks,
        "stats": stats,
    }


def arm(root, home, mixed, mode):
    if home.exists():
        raise ValueError("benchmark refuses existing profiles")
    os.environ.update(
        AUTOFIND_HOME=str(home),
        AUTOFIND_EMBEDDER="hashing",
        AUTOFIND_NO_THREADS="1",
        AUTOFIND_NATIVE_HASHING="1",
        AUTOFIND_PACKED_VECTOR_IPC="1",
        AUTOFIND_RAW_NEW_PATH="1",
        AUTOFIND_RAM_BM25="0",
        AUTOFIND_LOCAL_NAME_ONLY_BATCHES=mode,
    )
    from core.config import IndexConfig

    cfg = IndexConfig(home=home, extract_workers=2, ocr_enabled=False)
    cfg.ensure_home()
    result = {}
    first_ids = None
    for phase in ("first", "changed", "noop"):
        if phase == "changed":
            modify(root, mixed)
        data = measured_job(cfg, root)
        data["fp"], ids, data["details"] = fingerprint(cfg)
        data["row_id_signature"] = hashlib.sha256(repr(sorted(ids.items())).encode()).hexdigest()
        if first_ids is None:
            first_ids = ids
        else:
            assert ids == first_ids, "existing file IDs changed"
        result[phase] = data
    print(json.dumps({"mode": mode, **result}), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", nargs=3)
    parser.add_argument("--mixed", action="store_true")
    parser.add_argument("--order", default="01100110")
    args = parser.parse_args()
    if args.arm:
        arm(Path(args.arm[0]), Path(args.arm[1]), args.mixed, args.arm[2])
        return
    with tempfile.TemporaryDirectory(prefix="af-name-only-") as tmp:
        base = Path(tmp)
        root = base / "corpus"
        prepare(root, args.mixed)
        ref = {}
        reference_details = {}
        all_rows = []
        for i, mode in enumerate(args.order):
            modify(root, args.mixed, restore=True)
            result = subprocess.run(
                [
                    sys.executable,
                    __file__,
                    "--arm",
                    str(root),
                    str(base / f"home{i}"),
                    mode,
                    *(["--mixed"] if args.mixed else []),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            row = json.loads(result.stdout)
            expected_count = 5120 if args.mixed else 4096
            for phase in ("first", "changed", "noop"):
                data = row[phase]
                stats = data["stats"]
                assert stats["scanned"] == expected_count and stats["sensitive"] == 1
                expected_indexed = (
                    expected_count
                    if phase == "first"
                    else expected_count // 16
                    if phase == "changed"
                    else 0
                )
                assert (stats["indexed"], stats["skipped"]) == (
                    expected_indexed,
                    expected_count - expected_indexed,
                )
                details = data.pop("details")
                if phase in ref and data["fp"] != ref[phase]:
                    print(
                        "DIFFERENT SECTIONS",
                        mode,
                        phase,
                        [
                            i
                            for i, (a, b) in enumerate(
                                zip(
                                    details["sections"],
                                    reference_details[phase]["sections"],
                                    strict=True,
                                )
                            )
                            if a != b
                        ],
                        file=sys.stderr,
                    )
                    for i, (a, b) in enumerate(
                        zip(details["queries"], reference_details[phase]["queries"], strict=True)
                    ):
                        if a != b:
                            print(
                                "QUERY",
                                i,
                                a["query"],
                                [(x["path"], x["score"]) for x in b["hits"]],
                                [(x["path"], x["score"]) for x in a["hits"]],
                                file=sys.stderr,
                            )
                    raise AssertionError((mode, phase, data["fp"], ref[phase]))
                ref[phase] = data["fp"]
                reference_details[phase] = details
            print(json.dumps(row), flush=True)
            all_rows.append(row)
        for phase in ("first", "changed", "noop"):
            for metric in ("wall", "peak_mib", "processes"):
                a, b = [
                    statistics.median(r[phase][metric] for r in all_rows if r["mode"] == k)
                    for k in "01"
                ]
                print(phase, metric, a, b, 100 * (b - a) / a)


if __name__ == "__main__":
    main()
