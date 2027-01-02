"""Synthetic full Indra OCR A/B, kept separate from every real index/profile."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def fixtures():
    font = ImageFont.truetype(r"C:\Windows\Fonts\segoeui.ttf", 31)
    for i, angle in enumerate((7.5, -12.0, 0.0)):
        image = Image.new("RGB", (880, 570), "white")
        draw = ImageDraw.Draw(image)
        # Readable short documents, with distinct text and line spacing.
        if i == 1:
            lines = [
                "Отчет о проекте: синтетические данные",
                "Смета расходов, документы и поиск",
                "Номер заказа 1735 от 12 января",
                "Новый файл и результаты проверки",
                "Подпись: тестовый пример",
            ]
        else:
            lines = [
                f"Invoice {2040 + i}: synthetic test document",
                "Search system / Accurate transcription",
                "Project ledger 12894 / Total 09324",
                "The next document has unique content.",
                "Sample report with five text lines.",
            ]
        for row, line in enumerate(lines):
            draw.text((110, 75 + 77 * row), line, fill=(16, 20, 33), font=font)
        tilted = image.rotate(angle, resample=Image.Resampling.BILINEAR, fillcolor="white")
        if i == 2:
            tilted = tilted.transpose(Image.Transpose.ROTATE_90)
        yield tilted


def arm(args):
    os.environ.update(
        AUTOFIND_INDRA_PACK_DIR=str(args.pack),
        AUTOFIND_NATIVE_INDRA_DESKEW=args.arm,
        AUTOFIND_BOUNDED_INDRA_CJK_BATCH="1",
    )
    if args.combined:
        os.environ["AUTOFIND_NATIVE_INDRA_LINES"] = args.arm
        os.environ["AUTOFIND_LAZY_INDRA_RECOGNIZERS"] = args.arm
    from core.ocr import indra, ocr_page, result_dict
    from core.ocr.native_deskew import _load
    from core.ocr.native_indra import _load_reduce

    if args.combined and args.arm == "1" and _load_reduce() is None:
        raise RuntimeError("native line DLL missing or mismatched")
    if args.arm == "1" and _load() is None:
        raise RuntimeError("native DLL missing or mismatched")
    problem = indra.verify_pack()
    if problem:
        raise RuntimeError(problem)
    # Pin same provider, session thread budget and model weights in each arm.
    load_start = time.perf_counter()
    indra._CORE = indra.Engine.load(args.pack, threads=2)
    load_wall = time.perf_counter() - load_start
    pages = list(fixtures())
    original_score = indra._row_sharpness
    original_skew = indra.estimate_skew
    original_detect = indra.Engine.detect
    original_recognize = indra.Engine.recognize
    original_orientation = indra.Engine.orientation
    trace = []
    counts = [0]
    elapsed_score = [0.0]
    scores = hashlib.sha256()

    def score(ink, degrees):
        mark = time.perf_counter()
        result = original_score(ink, degrees)
        elapsed_score[0] += time.perf_counter() - mark
        counts[0] += 1
        scores.update(repr((ink.shape, degrees, result)).encode())
        return result

    def skew(page):
        result = original_skew(page)
        trace.append(["angle", result])
        return result

    def detect(self, page):
        boxes = original_detect(self, page)
        trace.append(["boxes", [(b.x0, b.y0, b.x1, b.y1) for b in boxes]])
        return boxes

    def recognize(self, page, boxes, vertical):
        result = original_recognize(self, page, boxes, vertical)
        trace.append(["lines", result])
        return result

    def orientation(self, page):
        turn = original_orientation(self, page)
        trace.append(["turn", turn])
        return turn

    indra._row_sharpness = score
    indra.estimate_skew = skew
    indra.Engine.detect = detect
    indra.Engine.recognize = recognize
    indra.Engine.orientation = orientation
    proc = psutil.Process()
    event = threading.Event()
    usage = [proc.memory_info().rss]

    def sample():
        while not event.is_set():
            usage[0] = max(usage[0], proc.memory_info().rss)
            event.wait(0.01)

    baseline_rss = usage[0]
    worker = threading.Thread(target=sample)
    worker.start()
    start = time.perf_counter()
    try:
        results = [result_dict(ocr_page(page, preferred="indra", cjk=False)) for page in pages]
    finally:
        wall = time.perf_counter() - start
        event.set()
        worker.join()
    assert all(r["engine"] == "indra" and len(r["text"]) > 80 for r in results), results
    # Return exact text/angles/boxes and scores, not just elapsed time.
    print(
        json.dumps(
            {
                "arm": args.arm,
                "wall": wall,
                "load_wall": load_wall,
                "baseline_mib": baseline_rss / 2**20,
                "peak_mib": usage[0] / 2**20,
                "score_seconds": elapsed_score[0],
                "score_calls": counts[0],
                "score_sha": scores.hexdigest(),
                "trace": trace,
                "results": results,
            },
            ensure_ascii=True,
        )
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pack", type=Path, required=True)
    parser.add_argument("--arm", choices=("0", "1"))
    parser.add_argument("--order", default="0110")
    parser.add_argument("--combined", action="store_true", help="compare both native kernels and lazy recognizers together")
    args = parser.parse_args()
    if args.arm is not None:
        arm(args)
        return
    expected = None
    for mode in args.order:
        run = subprocess.run(
            [sys.executable, __file__, "--pack", str(args.pack), "--arm", mode] + (["--combined"] if args.combined else []),
            capture_output=True,
            text=True,
        )
        if run.returncode:
            print(run.stdout, run.stderr, file=sys.stderr)
            raise SystemExit(run.returncode)
        row = json.loads(run.stdout)
        print(json.dumps(row, ensure_ascii=True), flush=True)
        facts = (row["score_calls"], row["score_sha"], row["trace"], row["results"])
        if expected is not None and facts != expected:
            raise RuntimeError("OCR, boxes, orientation, or angle scores changed")
        expected = facts


if __name__ == "__main__":
    main()
