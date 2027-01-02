"""Windows interactive scan ABBA on generated files; requires git baseline 12baded."""

import dataclasses
import gc
import hashlib
import os
import statistics
import subprocess
import sys
import tempfile
import time
import types
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def historical(path):
    name = "core._baseline_" + path
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    src = subprocess.check_output(["git", "show", "12baded:core/" + path + ".py"], cwd=ROOT)
    exec(compile(src, "baseline/" + path + ".py", "exec"), mod.__dict__)
    return mod


def fingerprint(cfg):
    from core.embed import HashingEmbedder
    from core.search import search_page
    from core.store import Store

    emb = HashingEmbedder()
    with Store(cfg.db_path, emb.name, emb.dim) as store:
        vals = []
        for sql in (
            "SELECT id,path,size,mtime,sha256,kind,doc_date,text_hash FROM files ORDER BY id",
            "SELECT hash,raw_len,block_size,offsets,data FROM file_texts ORDER BY hash",
            "SELECT * FROM chunks ORDER BY id",
            "SELECT * FROM file_vectors ORDER BY file_id",
            "SELECT * FROM symbols ORDER BY file_id,name",
            "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH 'invoice' ORDER BY rowid",
        ):
            vals.append([tuple(x) for x in store.conn.execute(sql)])
        for query in ("invoice 0401", "ext:mp4", "rarebarcode", "ext:md"):
            page = search_page(store, emb, query, limit=9)
            # Compare hit fields, score, order, snippets, total and facets.
            vals.append((page.total, [dataclasses.asdict(h) for h in page.hits], page.facets))
        return [hashlib.sha256(repr(v).encode()).hexdigest() for v in vals]


def main():
    with ExitStack() as cleanup:
        wd = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix="af-bound-")))
        os.environ.update(
            AUTOFIND_HOME=str(wd / "isolated-state"),
            AUTOFIND_EMBEDDER="hashing",
            AUTOFIND_RAM_BM25="0",
            AUTOFIND_NATIVE_HASHING="1",
            AUTOFIND_RAW_NEW_PATH="1",
            AUTOFIND_PACKED_VECTOR_IPC="1",
        )
        from core import api, index_scan, nameindex, scanner
        from core.config import IndexConfig

        cleanup.callback(gc.collect)
        cleanup.callback(nameindex.invalidate)
        base = historical("scanner")
        base.match_reason = historical("privacy").match_reason
        data = wd / "tree"
        data.mkdir()
        changed = {}
        for i in range(4096):
            d = data / f"group{i // 512:02d}" / f"archive{i // 64:03d}"
            d.mkdir(parents=True, exist_ok=True)
            ext = (
                "txt",
                "py",
                "md",
                "mp4",
                "mp4",
                "mp4",
                "mp4",
                "mp4",
                "mp4",
                "mp4",
                "mp4",
                "mp4",
            )[i % 12]
            p = d / f"record-{i:04d}.{ext}"
            payload = (
                f"def record_{i}():\n    return 'invoice {i:04d} rarebarcode {i % 13} finance'\n".encode()
                * 2
            )
            p.write_bytes(payload)
            mtime = 1700000000 + i
            os.utime(p, (mtime, mtime))
            if i % 7 == 0:
                changed[p] = (payload, mtime)
        # Ordinary tree without sensitive filenames, plus a separate positive control subfolder.
        if "--positive" in sys.argv:
            d = data / "examples"
            d.mkdir()
            for i in range(96):
                (d / f"secret-{i:04d}.txt").write_bytes(b"synthetic" * 12)
        out = []
        refs = {}
        scan_ref = None
        for idx, mode in enumerate("001101001"):
            home = wd / f"arm{idx}"
            cfg = IndexConfig(home=home, ocr_enabled=False, extract_workers=1)
            cfg.ensure_home()
            for p, (orig, stamp) in changed.items():
                p.write_bytes(orig)
                os.utime(p, (stamp, stamp))
            source = base if mode == "0" else scanner
            with patch.object(index_scan, "iter_entries", source.iter_entries):
                start = time.perf_counter()
                skips = []
                entries = list(source.iter_entries([str(data)], skipped=skips, defer_unknown=True))
                walk = time.perf_counter() - start
                report = (
                    [(entry.path, entry.size, entry.mtime, entry.kind) for entry in entries],
                    skips,
                )
                if scan_ref is not None:
                    assert scan_ref == report
                scan_ref = report
                row = {"arm": mode, "walk": walk, "walk_counts": [len(entries), len(skips)]}
                for phase in ("first", "changed", "noop"):
                    if phase == "changed":
                        for p, (orig, stamp) in changed.items():
                            p.write_bytes(orig + b"\n# modified")
                            os.utime(p, (stamp + 20000, stamp + 20000))
                    checks = [0]

                    def poll(checks=checks):
                        checks[0] += 1
                        return False

                    job = api.IndexJob(poll)
                    start = time.perf_counter()
                    assert job.start([str(data)], cfg, cfg.db_path, True)
                    job.thread.join(60)
                    rt = time.perf_counter() - start
                    snap = job.snapshot()
                    assert not snap["running"] and not snap["error"] and checks[0] > 0, snap
                    result = snap["result"]
                    assert not result["failed"], snap
                    assert result["sensitive"] == len(skips) and result["scanned"] == len(entries)
                    sig = fingerprint(cfg)
                    if phase in refs:
                        assert sig == refs[phase], (phase, mode, refs[phase], sig)
                    refs[phase] = sig
                    row[phase] = [
                        round(rt, 6),
                        result["indexed"],
                        result["skipped"],
                        result["sensitive"],
                        checks[0],
                    ]
                print(row, flush=True)
                if idx:
                    out.append(row)
        for k in ("walk", "first", "changed", "noop"):
            a, b = [
                statistics.median(r[k] if k == "walk" else r[k][0] for r in out if r["arm"] == m)
                for m in "01"
            ]
            print(k, a, b, 100 * (b - a) / a)
        print(
            "stage fingerprints:",
            {k: hashlib.sha256(repr(v).encode()).hexdigest() for k, v in refs.items()},
        )


if __name__ == "__main__":
    main()
