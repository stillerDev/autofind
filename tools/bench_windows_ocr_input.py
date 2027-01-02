"""Measure the interactive GUI indexing path on generated files only (Windows)."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

import psutil
from PIL import Image, ImageDraw, ImageFont

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))


def fixture(root, *, text_only=False):
    import numpy as np

    root.mkdir()
    font = ImageFont.truetype(r"C:\Windows\Fonts\segoeui.ttf", 33)
    for i in range(0 if text_only else 8):
        rng = np.random.default_rng(42 + i)
        size = (1280, 720)
        if i < 4:
            im = Image.fromarray(rng.integers(30, 220, (720, 1280, 3), dtype=np.uint8))
        else:
            im = Image.new("RGB", size, (25 * i, 17 * i, 14 * i))
        draw = ImageDraw.Draw(im)
        x = i * 18
        draw.rectangle((x, i * 9, x + 870, 440 + i * 9), fill="white")
        for j in range(6):
            draw.text(
                (x + 15, i * 9 + 17 + 60 * j),
                f"Invoice {i * 71 + j} / Search report {2030 + j} / Sample data",
                font=font,
                fill="black",
            )
        im.save(root / f"capture{i}.png")
    for i in range(96):
        ext = ("txt", "md", "py", "csv")[i % 4]
        (root / f"doc{i}.{ext}").write_text(
            f"def alpha_{i}(x):\n    return 'invoice {i}'\n" * 7, "utf-8"
        )
    for i in range(4):
        with zipfile.ZipFile(root / f"slides{i}.pptx", "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(
                "ppt/slides/slide1.xml",
                f'<a:t xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">Invoice slides {i}</a:t>',
            )


def arm(root, home, mode):
    if home.exists():
        raise ValueError("benchmark refuses existing profiles")
    os.environ.update(
        AUTOFIND_HOME=str(home), AUTOFIND_DIRECT_WINDOWS_OCR=mode, AUTOFIND_NATIVE_HASHING="1"
    )
    import sqlite3

    from core.api import IndexJob
    from core.config import IndexConfig
    from core.ocr import WindowsOcr

    if not WindowsOcr().available():
        raise SystemExit("Windows OCR unavailable")
    config = IndexConfig(home=home, extract_workers=2)
    checks = 0

    def cancel():
        nonlocal checks
        checks += 1
        return False

    job = IndexJob(cancel)
    proc = psutil.Process()
    stop = threading.Event()
    usage = [0, 0]

    def sample():
        while not stop.is_set():
            tree = [proc, *proc.children(recursive=True)]
            rss = 0
            for p in tree:
                try:
                    rss += p.memory_info().rss
                except psutil.Error:
                    pass
            usage[0] = max(usage[0], rss)
            usage[1] = max(usage[1], len(tree))
            stop.wait(0.015)

    th = threading.Thread(target=sample)
    th.start()
    start = time.perf_counter()
    try:
        job.start([str(root)], config, config.db_path, False)
        job.thread.join()
    finally:
        stop.set()
        th.join()
    wall = time.perf_counter() - start
    snap = job.snapshot()
    assert not snap["error"], snap
    with sqlite3.connect(config.db_path) as c:
        sqls = [
            "select path,size,mtime,sha256,kind,doc_date,text_hash from files order by path",
            "select hash,raw_len,block_size,offsets,data from file_texts order by hash",
            "select f.path,c.ord,c.start,c.len from chunks c join files f on f.id=c.file_id order by 1,2",
            "select f.path,v.dim,v.bits from file_vectors v join files f on f.id=v.file_id order by 1",
            "select path,sha256,width,height,thumb,ocr_text,ocr_engine,phash,ocr_boxes from images order by path",
            "select f.path,v.dim,v.vec from vectors v join images i on i.id=v.owner_id join files f on f.id=i.file_id order by 1",
            "select f.path,s.name,s.kind,s.line from symbols s join files f on f.id=s.file_id order by 1,2,3,4",
            "select f.path,c.ord from chunks_fts join chunks c on c.id=chunks_fts.rowid join files f on f.id=c.file_id where chunks_fts match 'invoice' order by 1,2",
        ]

        evidence = {}
        for q in sqls:
            rows = list(c.execute(q))
            evidence[q.split(" from ")[0]] = hashlib.sha256(repr(rows).encode()).hexdigest()
        texts = list(c.execute("select ocr_text from images"))
        print(
            json.dumps(
                {
                    "mode": mode,
                    "wall": wall,
                    "peak_mib": usage[0] / 2**20,
                    "processes": usage[1],
                    "cancel_polls": checks,
                    "ocr_chars": sum(len(r[0] or "") for r in texts),
                    "results": snap["result"],
                    "fp": evidence,
                },
                default=str,
            )
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", nargs=3)
    parser.add_argument("--order", default="0110")
    parser.add_argument("--text-only", action="store_true")
    args = parser.parse_args()
    if args.arm:
        arm(Path(args.arm[0]), Path(args.arm[1]), args.arm[2])
        return
    with tempfile.TemporaryDirectory(prefix="autofind-w122-ocr-") as tmp:
        base = Path(tmp)
        root = base / "fixture"
        fixture(root, text_only=args.text_only)
        fingerprint = None
        for i, k in enumerate(args.order):
            result = subprocess.run(
                [sys.executable, __file__, "--arm", str(root), str(base / f"home{i}"), k],
                check=True,
                capture_output=True,
                text=True,
            )
            print(result.stdout.strip(), flush=True)
            row = json.loads(result.stdout)
            if row["results"]["failed"] or not row["cancel_polls"]:
                raise RuntimeError("index failed or cancellation checks did not execute")
            if fingerprint is not None and row["fp"] != fingerprint:
                raise RuntimeError("persisted fingerprints differed across arms")
            fingerprint = row["fp"]


if __name__ == "__main__":
    main()
