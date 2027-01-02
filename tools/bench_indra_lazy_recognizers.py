"""Pinned-pack synthetic OCR + actual run_index A/B. No model downloads."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def fixtures(corpus: Path) -> None:
    from PIL import Image, ImageDraw, ImageFont

    corpus.mkdir()
    fonts = Path(os.environ["WINDIR"]) / "Fonts"
    latin = ImageFont.truetype(str(fonts / "arial.ttf"), 43)
    cjk = ImageFont.truetype(str(fonts / "msyh.ttc"), 43)
    hebrew = ImageFont.truetype(str(fonts / "DavidLibre-Regular.ttf"), 43)
    world = ImageFont.truetype(str(fonts / "Nirmala.ttc"), 43)
    latins = [("AutoFind invoice and research notes 2027", latin),
              ("Пример локального поиска документов", latin),
              ("Важные файлы и отчеты января", latin),
              ("Memory and architecture report number 22", latin)]
    asian = [("今天我们研究本地文件搜索的速度", cjk),
             ("中文文档内容与索引文件管理", cjk),
             ("这个工具可以帮助用户查找资料", cjk)]
    # Pillow in this Windows fixture has no RAQM shaping. Hebrew uses
    # non-joining letters and the lines contain no mixed-direction numerals;
    # explicitly reverse them for a correct visual RTL raster.
    rtl = [(text[::-1], hebrew) for text in (
        "דוח חיפוש מקומי של קבצים",
        "זאת דוגמה למפתח של מסמכים",
        "מידע חשוב על זיכרון ומהירות",
    )]
    thai = ImageFont.truetype(str(fonts / "LeelawUI.ttf"), 43)
    hindi = [("दस्तावेज़ खोज और सूचकांक की जानकारी", world),
             ("ภาษาไทย ค้นหาไฟล์ในเครื่อง", thai),
             ("ระบบจัดเก็บข้อมูล การทดสอบ", thai)]
    pages = {
        "latin": latins,
        "cjk": asian,
        "rtl": rtl,
        "world": hindi,
        "mixed": [latins[0], asian[0], rtl[0], hindi[0]],
    }
    for name, lines in pages.items():
        with Image.new("RGB", (1100, 100 + 72 * len(lines)), "white") as image:
            draw = ImageDraw.Draw(image)
            for i, (line, font) in enumerate(lines):
                draw.text((40, 35 + 72*i), line, font=font, fill="black")
            image.save(corpus / f"{name}.png")


def sample():
    own = psutil.Process()
    ws = uss = 0
    for process in [own, *own.children(recursive=True)]:
        try:
            info = process.memory_full_info()
            ws += info.rss
            uss += info.uss
        except psutil.Error:
            pass
    return [round(ws/2**20, 2), round(uss/2**20, 2)]


def stage(name, fn, sessions):
    start = time.perf_counter()
    before = sample()
    peak = before[:]
    stop = threading.Event()
    def poll():
        while not stop.is_set():
            peak[:] = map(max, peak, sample())
            stop.wait(.025)
    watcher = threading.Thread(target=poll)
    watcher.start()
    try:
        value = fn()
    finally:
        stop.set()
        watcher.join()
    after = sample()
    return value, {"phase": name, "seconds": round(time.perf_counter()-start, 4),
                   "before_ws_uss": before, "after_ws_uss": after,
                   "peak_ws_uss": list(map(max, peak, after)),
                   "created_models": list(sessions)}


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=True,
                                     default=lambda value: value.hex()).encode()).hexdigest()


def child(corpus: Path, option: str):
    from core import ocr
    from core.ocr import indra

    assert indra.verify_pack() is None, "benchmark requires the pinned model pack"
    created = []
    calls = []
    old_session = indra._session
    def open_session(path, threads):
        start = time.perf_counter()
        session = old_session(path, threads)
        created.append(path.name)
        calls.append({"name": path.name, "seconds": round(time.perf_counter()-start, 4)})
        return session
    indra._session = open_session

    raw_readings = []
    orig_recognize = indra.Engine.recognize
    def trace_lines(self, page, boxes, vertical):
        result = orig_recognize(self, page, boxes, vertical)
        raw_readings.append(result)
        return result
    indra.Engine.recognize = trace_lines

    phases = []
    if option == "ocr":
        signatures = []
        for name in ("latin", "cjk", "rtl", "world", "mixed"):
            for rep in ("first", "repeat"):
                raw_readings.clear()
                result, metrics = stage(
                    name+"-"+rep,
                    lambda name=name: ocr.ocr_image(corpus/f"{name}.png", preferred="indra", cjk=False),
                    created,
                )
                assert result.text.strip() and result.engine == "indra", (name, result.engine)
                payload = asdict(result)
                signatures.append((name, rep, digest((payload, raw_readings))))
                phases.append({**metrics, "engine": result.engine,
                               "line_count": len(result.lines), "signature": signatures[-1][-1]})
        assert set(created) == set(indra.PACK_FILES)-{"meta.json"}, created
        for a,b in zip(signatures[::2], signatures[1::2]):
            assert a[-1] == b[-1], (a,b)
        return {"mode": os.environ["AUTOFIND_LAZY_INDRA_RECOGNIZERS"], "kind": option,
                "sessions": calls, "phases": phases, "fingerprint": digest(signatures)}

    from core.config import IndexConfig
    from core.embed import HashingEmbedder
    from core.indexer import run_index
    from core.store import Store

    cfg = IndexConfig(home=Path(os.environ["AUTOFIND_HOME"]), ocr_engine="indra",
                      ocr_enabled=True, ocr_cjk=False, privacy=False)
    embedder = HashingEmbedder()
    roots = [corpus / "latin.png"] if option == "latin-index" else [corpus]
    expected = 1 if option == "latin-index" else 5
    with Store(cfg.db_path, embedder.name, embedder.dim) as store:
        report, m = stage("run_index",
                          lambda: run_index(roots, cfg, store, embedder, workers=1,
                                            interactive=True),
                          created)
        assert report.indexed == expected and report.failed == 0 and report.ocr_empty == 0, report.as_dict()
        c = store.conn
        rows = [tuple(row) for row in c.execute(
            "SELECT path,sha256,width,height,size,mtime,thumb,ocr_text,ocr_engine,phash FROM images ORDER BY path")]
        assert len(rows) == expected and all(row[7].strip() and row[8] == "indra" for row in rows)
        texts = [tuple(row) for row in c.execute("SELECT hash,raw_len,block_size,offsets,data FROM file_texts ORDER BY hash")]
        chunks = [tuple(row) for row in c.execute(
            "SELECT files.path,chunks.ord,chunks.start,chunks.len FROM chunks JOIN files ON chunks.file_id=files.id "
            "ORDER BY files.path,chunks.ord")]
        bits = [tuple(row) for row in c.execute(
            "SELECT files.path,file_vectors.dim,file_vectors.bits FROM file_vectors JOIN files ON files.id=file_vectors.file_id "
            "ORDER BY files.path")]
        fingerprint = digest([rows, texts, chunks, bits])
    return {"mode": os.environ["AUTOFIND_LAZY_INDRA_RECOGNIZERS"], "kind": option,
            "sessions": calls, "phases": [m], "fingerprint": fingerprint,
            "index": {"indexed": report.indexed, "failed": report.failed,
                      "ocr_empty": report.ocr_empty, "ocr_s": report.timings.get("ocr")}}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pack", type=Path, required=True)
    parser.add_argument("--modes", default="0110")
    parser.add_argument("--kind", choices=("ocr", "index", "latin-index", "both"), default="both")
    parser.add_argument("--child", type=Path)
    args = parser.parse_args()
    if args.child:
        print(json.dumps(child(args.child, args.kind)), flush=True)
        return
    with tempfile.TemporaryDirectory(prefix="af-indra-lazy-") as directory:
        root = Path(directory)
        corpus = root/"images"
        fixtures(corpus)
        # No model downloads, user profile or corpus reads. Every child uses
        # only the supplied pinned model directory and a temporary home.
        kinds = ["ocr", "index", "latin-index"] if args.kind == "both" else [args.kind]
        for kind in kinds:
            fingerprints = set()
            for i, mode in enumerate(args.modes):
                assert mode in ("0", "1")
                home = root/f"{kind}-{i}"
                home.mkdir()
                env = {k:v for k,v in os.environ.items() if not k.startswith("AUTOFIND_")}
                env.update(AUTOFIND_HOME=str(home), AUTOFIND_INDRA_PACK_DIR=str(args.pack.resolve()),
                           AUTOFIND_LAZY_INDRA_RECOGNIZERS=mode, AUTOFIND_EMBEDDER="hashing",
                           AUTOFIND_BOUNDED_INDRA_CJK_BATCH="1", AUTOFIND_TILED_INDRA_GRAY="1",
                           AUTOFIND_STREAM_INDRA_CROPS="1", OMP_NUM_THREADS="2",
                           OPENBLAS_NUM_THREADS="2", MKL_NUM_THREADS="2", PYTHONHASHSEED="0")
                p = subprocess.run([sys.executable, __file__, "--pack", str(args.pack), "--child",
                                    str(corpus), "--kind", kind], env=env, cwd=ROOT, check=True,
                                   stdout=subprocess.PIPE, text=True, encoding="utf-8")
                row = json.loads(p.stdout.strip().splitlines()[-1])
                print(json.dumps(row), flush=True)
                fingerprints.add(row["fingerprint"])
            assert len(fingerprints) == 1, fingerprints


if __name__ == "__main__":
    main()
