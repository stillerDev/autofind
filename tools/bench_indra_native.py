"""Profile real Indra and compare Rust reductions using synthetic text only."""

from __future__ import annotations

import hashlib
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def report(**fields):
    print(json.dumps(fields, ensure_ascii=True), flush=True)


def fixtures():
    from PIL import Image, ImageDraw, ImageFont

    arial = ImageFont.truetype(r"C:\Windows\Fonts\arial.ttf", 28)
    cjk = ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", 26)
    page = Image.new("RGB", (1500, 1000), "white")
    draw = ImageDraw.Draw(page)
    for i in range(20):
        if i % 3 == 0:
            s = f"Синтетический отчёт авто поиск номер {i:03d} 12345"
        elif i % 3 == 1:
            s = f"AutoFind synthetic invoice report {i:03d} unique sample"
        else:
            s = f"中文文字测试 自动搜索 文档 {i:03d} 日本語"
        draw.text((40, 35 + i * 46), s, font=cjk if i % 3 == 2 else arial, fill="black")
    yield "mixed", page

    page = Image.new("RGB", (2048, 1536), "white")
    draw = ImageDraw.Draw(page)
    arial = ImageFont.truetype(r"C:\Windows\Fonts\arial.ttf", 27)
    for i in range(38):
        s = f"Local archive report number {i:03d} 12345   Synthetic searchable document"
        draw.text((32, 24 + i * 39), s, font=arial, fill="black")
    yield "dense", page

    page = Image.new("RGB", (1000, 700), "white")
    draw = ImageDraw.Draw(page)
    for i in range(4):
        draw.text((40, 70 + i * 145), f"Invoice {i:03d} test phrase", font=arial, fill="black")
    yield "sparse", page


def snapshot(boxes):
    import struct

    return b"".join(struct.pack("<dddd", b.x0, b.y0, b.x1, b.y1) for b in boxes)


def run_profiles(engine, cases, compare=False):
    import numpy as np

    from core.ocr import indra, native_indra

    decode = indra.decode_lines
    original_run = indra._run
    original_native = native_indra.reduce_lines
    names = {
        id(engine.det): "detector",
        id(engine.rec): "recognizer",
        id(engine.orient): "orientation",
        id(engine.script): "script",
    }
    names.update({id(group.session): "rec_" + group.name for group in engine.groups})
    captured = []
    stage_times = {}
    actual_native = []

    def timed_run(session, feed):
        t = time.perf_counter()
        result = original_run(session, feed)
        stage_times.setdefault(names.get(id(session), "other"), []).append(time.perf_counter() - t)
        return result

    def capture(logits, h, w):
        t = time.perf_counter()
        boxes = decode(logits, h, w)
        captured.append((logits, h, w, snapshot(boxes), (time.perf_counter() - t) * 1000))
        return boxes

    def counted(*args, **kwargs):
        stats = original_native(*args, **kwargs)
        actual_native.append(stats is not None)
        return stats

    for name, img in cases:
        os.environ["AUTOFIND_NATIVE_INDRA_LINES"] = "0"
        page = indra.gray_from_image(img)
        captured.clear()
        stage_times.clear()
        with patch.object(indra, "decode_lines", capture), patch.object(indra, "_run", timed_run):
            t = time.perf_counter()
            text = engine.read(page)
            wall = (time.perf_counter() - t) * 1000
        assert text.strip(), name
        report(
            page=name,
            text_chars=len(text),
            lines=len(text.splitlines()),
            wall_ms=round(wall, 3),
            inference_ms={k: round(sum(v) * 1000, 3) for k, v in stage_times.items()},
            decode_calls=len(captured),
            decode_ms=round(sum(x[-1] for x in captured), 3),
        )
        reference = list(captured)
        if compare:
            captured.clear()
            actual_native.clear()
            os.environ["AUTOFIND_NATIVE_INDRA_LINES"] = "1"
            with (
                patch.object(indra, "decode_lines", capture),
                patch.object(native_indra, "reduce_lines", counted),
            ):
                t = time.perf_counter()
                candidate = engine.read(page)
                new_wall = (time.perf_counter() - t) * 1000
            assert actual_native and all(actual_native)
            assert text == candidate, name
            assert [(x[1], x[2], x[3]) for x in reference] == [
                (x[1], x[2], x[3]) for x in captured
            ], name
            report(
                page=name,
                text_sha=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                native_wall_ms=round(new_wall, 3),
                exact_text_and_boxes=True,
            )
            if name == "dense":
                # Real logits at the detector's adaptive maximum input side.
                captured.clear()
                os.environ["AUTOFIND_NATIVE_INDRA_LINES"] = "0"
                with patch.object(indra, "decode_lines", capture):
                    engine._detect_at(page, indra.ADAPTIVE_MAX_SIDE)
                reference.extend(captured)
        for logits, h, w, expected, _ in reference:
            out = logits[0] if logits.ndim == 4 else logits
            owns = int(np.count_nonzero(out[0] > indra.CORE_THRESHOLD))
            assert logits.dtype == np.float32
            times = {0: [], 1: []}
            peaks = {}
            successful = 0
            with patch.object(native_indra, "reduce_lines", counted):
                for arm in [0, 1, 1, 0] * 6 if compare else [0] * 12:
                    os.environ["AUTOFIND_NATIVE_INDRA_LINES"] = str(arm)
                    actual_native.clear()
                    t = time.perf_counter()
                    boxes = decode(logits, h, w)
                    elapsed = (time.perf_counter() - t) * 1000
                    assert snapshot(boxes) == expected
                    if arm == 1:
                        assert actual_native == [True]
                    successful += sum(actual_native)
                    times[arm].append(elapsed)
            for arm in (0, 1) if compare else (0,):
                os.environ["AUTOFIND_NATIVE_INDRA_LINES"] = str(arm)
                decode(logits, h, w)
                tracemalloc.start()
                decode(logits, h, w)
                _, peaks[arm] = tracemalloc.get_traced_memory()
                tracemalloc.stop()
            report(
                page=name,
                shape=list(logits.shape),
                owned=owns,
                boxes=len(expected) // 32,
                decode_median_ms={k: round(statistics.median(v), 3) for k, v in times.items() if v},
                traced_peak_bytes=peaks,
                native_calls=successful,
            )


def index_arm(home, corpus):
    from core import indexer
    from core.config import IndexConfig
    from core.embed import HashingEmbedder
    from core.ocr import indra, native_indra
    from core.store import Store

    cfg = IndexConfig(
        home=home, ocr_engine="indra", ocr_cjk=False, extract_workers=1, privacy=False
    )
    cfg.ensure_home()
    embedder = HashingEmbedder()
    captured = []
    decode = indra.decode_lines
    original = native_indra.reduce_lines
    native_calls = []

    def capture(logits, h, w):
        boxes = decode(logits, h, w)
        captured.append(snapshot(boxes))
        return boxes

    def counted(*args, **kwargs):
        stats = original(*args, **kwargs)
        native_calls.append(stats is not None)
        return stats

    with Store(cfg.db_path, embedder.name, embedder.dim, ram_bm25=False) as store:
        with (
            patch.object(indra, "decode_lines", capture),
            patch.object(native_indra, "reduce_lines", counted),
        ):
            t = time.perf_counter()
            stats = indexer.run_index([corpus], cfg, store, embedder, workers=1)
            elapsed = time.perf_counter() - t
        assert stats.indexed == 2 and stats.failed == 0 and stats.images == 2, stats.as_dict()
        assert captured
        rows = [
            tuple(row)
            for row in store.conn.execute("SELECT ocr_engine,ocr_text FROM images ORDER BY path")
        ]
        assert len(rows) == 2 and all(r[0] == "indra" and r[1] for r in rows), rows
        digest = hashlib.sha256()
        for table in (
            "dirs",
            "file_rows",
            "file_texts",
            "chunks",
            "file_vectors",
            "images",
            "vectors",
            "symbols",
        ):
            columns = [
                str(row[1])
                for row in store.conn.execute(f"PRAGMA table_info({table})")
                if row[1] != "indexed_at"
            ]
            assert columns, table
            selected = ", ".join(columns)
            contents = [
                tuple(row)
                for row in store.conn.execute(f"SELECT {selected} FROM {table} ORDER BY 1")
            ]
            digest.update(table.encode() + repr(contents).encode("utf-8"))
        report(
            index_seconds=round(elapsed, 3),
            indexed=stats.indexed,
            failed=stats.failed,
            engines=[r[0] for r in rows],
            text_lengths=[len(r[1]) for r in rows],
            index_sha=digest.hexdigest(),
            boxes_sha=hashlib.sha256(b"".join(captured)).hexdigest(),
            detector_calls=len(captured),
            native_calls=sum(native_calls),
        )


def index_ab():
    # Separate fresh processes, same immutable input paths, no inherited
    # personal data paths. Observe Windows working set, including model load
    # and allocations; it is not an isolated decoder-allocation estimate.
    import psutil

    with tempfile.TemporaryDirectory(prefix="af-indra-native-") as directory:
        base = Path(directory)
        corpus = base / "corpus"
        corpus.mkdir()
        for name, img in list(fixtures())[:2]:
            img.save(corpus / (name + ".png"))
        expected = None
        for arm in (0, 1, 1, 0):
            home = base / ("home-" + str(time.monotonic_ns()))
            env = {
                **os.environ,
                "AUTOFIND_HOME": str(home),
                "AUTOFIND_NATIVE_INDRA_LINES": str(arm),
            }
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "index-arm",
                    str(home),
                    str(corpus),
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                text=True,
            )
            process = psutil.Process(proc.pid)
            peak = 0
            deadline = time.monotonic() + 120
            while proc.poll() is None:
                if time.monotonic() > deadline:
                    proc.kill()
                    stdout, _ = proc.communicate(timeout=10)
                    raise RuntimeError(f"isolated indexing child timed out: {stdout}")
                try:
                    memory = process.memory_info()
                    peak = max(peak, memory.rss, getattr(memory, "peak_wset", 0))
                except psutil.NoSuchProcess:
                    break
                time.sleep(0.005)
            stdout, _ = proc.communicate(timeout=10)
            assert proc.returncode == 0, stdout
            results = json.loads(stdout.strip().splitlines()[-1])
            parity = {
                key: results[key]
                for key in (
                    "indexed",
                    "failed",
                    "engines",
                    "text_lengths",
                    "index_sha",
                    "boxes_sha",
                    "detector_calls",
                )
            }
            if expected is None:
                expected = parity
            assert parity == expected, (arm, parity, expected)
            assert (results["native_calls"] > 0) == bool(arm)
            report(arm=arm, peak_working_set_bytes=peak, **results)


if __name__ == "__main__":
    os.environ.update(AUTOFIND_BOUNDED_INDRA_CJK_BATCH="1", AUTOFIND_TILED_INDRA_GRAY="1")
    assert "AUTOFIND_HOME" in os.environ, "point AUTOFIND_HOME to an isolated scratch home"
    assert "AUTOFIND_INDRA_PACK_DIR" in os.environ, "point explicitly to pinned model directory"
    from core.ocr import indra

    assert indra.verify_pack() is None, "pack verification failed"
    if len(sys.argv) > 1 and sys.argv[1] == "index-arm":
        index_arm(Path(sys.argv[2]), Path(sys.argv[3]))
    elif len(sys.argv) > 1 and sys.argv[1] == "index":
        index_ab()
    else:
        engine = indra.Engine.load(indra.pack_dir(), threads=2)
        run_profiles(
            engine, list(fixtures()), compare=len(sys.argv) > 1 and sys.argv[1] == "compare"
        )
