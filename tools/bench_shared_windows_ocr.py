"""Synthetic Windows OCR primary-tier A/B, no filesystem data or models fetched."""
from __future__ import annotations

import os
import statistics
import sys
import time
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import ocr
from core.ocr import engine


def main():
    os.environ["AUTOFIND_DIRECT_WINDOWS_OCR"] = "1"
    packs = [engine.WindowsOcr("ru"), engine.WindowsOcr("en-US")]
    if not all(pack.available() for pack in packs):
        raise SystemExit("ru and en-US Windows OCR language packs required")
    font = ImageFont.truetype(r"C:\Windows\Fonts\segoeui.ttf", 32)
    pages = []
    for i in range(12):
        for dense in (False, True):
            size = (1920, 1080) if i % 2 == 0 else (1600, 900)
            im = Image.new("RGB", size, "white" if i % 3 else "#202835")
            draw = ImageDraw.Draw(im)
            ink = "black" if i % 3 else "white"
            msg = ("Synthetic document invoice 84125 test report" if i % 2 else
                   "Синтетический документ тестовая строка 84125") if dense else ("OK" if i % 3 else "")
            draw.text((40 + 3*i, 65), msg, fill=ink, font=font)
            if dense:
                draw.text((40, 145), "File search and OCR validation", fill=ink, font=font)
            pages.append(("dense" if dense else "sparse", im))
    samples = {0: [], 1: []}
    counters = {0: [], 1: []}
    parity = None
    bitmap = engine._direct_ocr_bitmap
    with patch.object(ocr, "_cached", lambda *_: packs):
        for _, im in pages[:4]:
            ocr.ocr_page(im, cjk=False)
        for arm in (0, 1, 1, 0, 1, 0, 0, 1):
            os.environ["AUTOFIND_SHARE_WINDOWS_OCR_BITMAP"] = str(arm)
            result = []
            times = {"sparse": 0.0, "dense": 0.0}
            counts = {"sparse": 0, "dense": 0}
            with (patch.object(engine, "_direct_ocr_bitmap", wraps=bitmap) as direct_old,
                  patch.object(ocr, "_direct_ocr_bitmap", wraps=bitmap) as direct_new):
                for category, im in pages:
                    before = direct_old.call_count + direct_new.call_count
                    start = time.perf_counter()
                    recognized = ocr.ocr_page(im, cjk=False)
                    times[category] += (time.perf_counter() - start) * 1000
                    counts[category] += direct_old.call_count + direct_new.call_count - before
                    result.append(ocr.result_dict(recognized))
            if parity is None:
                parity = result
            assert result == parity, f"payload mismatch arm {arm}"
            samples[arm].append(times)
            counters[arm].append(counts)
            print(arm, times, counts, flush=True)
    for category in ("sparse", "dense"):
        print(category, "median ms", *(round(statistics.median(t[category] for t in samples[arm]), 2) for arm in (0, 1)),
              "bitmap builds", counters[0][0][category], counters[1][0][category])
    print("full payloads exact", len(pages) * 8)


if __name__ == "__main__":
    main()
