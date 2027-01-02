"""Actual single-image indexing plus mixed OCR through the production loader."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def smoke(corpus):
    from core import ocr
    from core.config import IndexConfig
    from core.embed import HashingEmbedder
    from core.indexer import run_index
    from core.ocr import indra
    from core.store import Store
    from tools.bench_indra_lazy_recognizers import digest
    from tools.bench_indra_ort_mmap import arrays_digest

    graph_rows = []
    line_rows = []
    original = indra._run
    original_recognize = indra.Engine.recognize
    def trace(session, feed):
        out = original(session, feed)
        graph_rows.append({"inputs": arrays_digest(feed), "outputs": arrays_digest(out)})
        return out
    def line_trace(self, page, boxes, vertical):
        result = original_recognize(self, page, boxes, vertical)
        line_rows.append(result)
        return result
    indra._run = trace
    indra.Engine.recognize = line_trace

    def mappings():
        return sorted({Path(m.path).name for m in psutil.Process().memory_maps(grouped=True)
                       if m.path.lower().endswith(".ort")})

    cfg = IndexConfig(home=Path(os.environ["AUTOFIND_HOME"]), ocr_engine="indra",
                      ocr_enabled=True, ocr_cjk=False, privacy=False)
    e = HashingEmbedder()
    with Store(cfg.db_path, e.name, e.dim) as store:
        report = run_index([corpus/"latin.png"], cfg, store, e, workers=1, interactive=True)
        assert report.indexed == 1 and report.failed == 0 and report.ocr_empty == 0
        c = store.conn
        rows = [tuple(row) for row in c.execute(
            "SELECT path,sha256,width,height,size,mtime,thumb,ocr_text,ocr_engine,phash FROM images ORDER BY path")]
        assert len(rows) == 1 and rows[0][7].strip() and rows[0][8] == "indra"
        packed = [tuple(row) for row in c.execute(
            "SELECT hash,raw_len,block_size,offsets,data FROM file_texts ORDER BY hash")]
        chunks = [tuple(row) for row in c.execute(
            "SELECT files.path,chunks.ord,chunks.start,chunks.len FROM chunks JOIN files ON chunks.file_id=files.id "
            "ORDER BY files.path,chunks.ord")]
        bits = [tuple(row) for row in c.execute(
            "SELECT files.path,file_vectors.dim,file_vectors.bits FROM file_vectors JOIN files ON files.id=file_vectors.file_id "
            "ORDER BY files.path")]
        stored = digest([rows, packed, chunks, bits])
    index_graphs = digest([graph_rows, line_rows])
    graph_rows.clear()
    line_rows.clear()
    first_maps = mappings()
    mixed = ocr.ocr_image(corpus/"mixed.png", preferred="indra", cjk=False)
    assert mixed.engine == "indra" and mixed.text.strip()
    final_maps = mappings()
    mm = os.environ.get("AUTOFIND_INDRA_ORT_MMAP") == "1"
    lazy = os.environ.get("AUTOFIND_LAZY_INDRA_RECOGNIZERS") == "1"
    if mm:
        assert len(first_maps) == (4 if lazy else 7), first_maps
        assert set(first_maps) <= set(final_maps)
    else:
        assert not first_maps and not final_maps
    return {"mapped": mm, "lazy": lazy, "stored": stored, "index_graphs": index_graphs,
            "mixed": digest([asdict(mixed), graph_rows, line_rows]), "latin_maps": first_maps,
            "mixed_maps": final_maps, "ocr_engine": mixed.engine}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pack", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--child", type=Path)
    args = parser.parse_args()
    if args.child:
        print(json.dumps(smoke(args.child)), flush=True)
        return
    from tools.bench_indra_lazy_recognizers import fixtures

    with tempfile.TemporaryDirectory(prefix="af-ort-integration-") as directory:
        root = Path(directory)
        corpus = root/"images"
        fixtures(corpus)
        keys = set()
        for i, (mapped, lazy) in enumerate((("0","0"),("1","0"),("1","1"))):
            home = root/f"home-{i}"
            home.mkdir()
            env = {k:v for k,v in os.environ.items() if not k.startswith("AUTOFIND_")}
            env.update(AUTOFIND_HOME=str(home), AUTOFIND_INDRA_PACK_DIR=str(args.pack.resolve()),
                       AUTOFIND_INDRA_ORT_PACK_DIR=str(args.cache.resolve()),
                       AUTOFIND_INDRA_ORT_MMAP=mapped, AUTOFIND_LAZY_INDRA_RECOGNIZERS=lazy,
                       AUTOFIND_BOUNDED_INDRA_CJK_BATCH="1", AUTOFIND_EMBEDDER="hashing",
                       OMP_NUM_THREADS="2", OPENBLAS_NUM_THREADS="2", MKL_NUM_THREADS="2", PYTHONHASHSEED="0")
            p = subprocess.run([sys.executable, __file__, "--pack", str(args.pack),
                                "--cache", str(args.cache), "--child", str(corpus)],
                               cwd=ROOT, env=env, check=True, text=True, stdout=subprocess.PIPE,
                               encoding="utf-8")
            row = json.loads(p.stdout.strip().splitlines()[-1])
            print(json.dumps(row), flush=True)
            keys.add((row["stored"], row["index_graphs"], row["mixed"]))
        assert len(keys) == 1, keys


if __name__ == "__main__":
    main()
