"""Synthetic, disposable, real HTTP search benchmark for filename-mask tabs."""

from __future__ import annotations

import json
import os
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix="af-tabs-") as directory:
        home = Path(directory)
        os.environ.update(
            AUTOFIND_HOME=str(home),
            AUTOFIND_EMBEDDER="hashing",
            AUTOFIND_NATIVE_LISTING="1",
            AUTOFIND_FAST_NAME_SLICE="1",
            AUTOFIND_LAZY_LISTING_PAGE="1",
        )
        from core import api, nameindex, search
        from core.config import IndexConfig
        from core.custom_types import coerce_types, save_types
        from core.embed import HashingEmbedder
        from core.store import Store

        config = IndexConfig(home=home)
        config.ensure_home()
        e = HashingEmbedder()
        n = int(os.environ.get("AF_BENCH_ROWS", "24576"))
        db = home / "index.db"
        stems = [
            "PHOTO_",
            "Report-",
            "IMG_",
            "screenshot",
            "screen shot ",
            "snip",
            "snap",
            "СНИМОК",
            "СкРиН",
            "手帳",
            "海🌊",
            "İstanbul ",
            "archive_",
            "scan",
            "abc",
            "Σ",
        ]

        def rows():
            for i in range(n):
                ext = ["png", "jpg", "txt", "pdf"][(i // 12) % 4]
                name = stems[i % len(stems)] + str(i % 41) + "." + ext
                yield (
                    i + 1,
                    1 + i // 32,
                    name,
                    100 + i % 7,
                    i % 13,
                    "image" if ext in ("png", "jpg") else "text",
                )

        with Store(db, e.name, e.dim, ram_bm25=False) as w:
            w.conn.executemany(
                "INSERT INTO dirs(dir_id,path) VALUES(?,?)",
                ((i + 1, f"C:/TabBench/report.png/section-{i:04d}") for i in range((n + 31) // 32)),
            )
            w.conn.executemany(
                "INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at) "
                "VALUES(?,?,?,?,?,x'01',?,1)",
                rows(),
            )
            w.commit()
        masks = {
            "photo": ["photo_*.png"],
            "reports": ["report-*.pdf", "*archive*", "*.jpg", "i̇s*.txt"],
            "absent": ["nofile-*.absent"],
            "suffix": ["*.jpg", "*.pdf"],
            "raresuffix": ["*.invalidextension"],
            "slow": ["???[0-9]*.txt"],
        }
        save_types(home, coerce_types([{"id": k, "name": k, "masks": v} for k, v in masks.items()]))
        server, url = api.start_server(db, config, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original = search._match_glob_candidates
        mask_times = []

        def timed(*args, **kwargs):
            t = time.perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                mask_times.append((time.perf_counter() - t) * 1000)

        def run(args):
            api.clear_search_cache()
            t = time.perf_counter()
            with urlopen(
                url + "api/search?" + urlencode(dict(limit=17, warmup=1, **args)), timeout=30
            ) as resp:
                payload = json.load(resp)
            ms = (time.perf_counter() - t) * 1000
            payload.pop("ms", None)
            return ms, payload

        cases = [(k, "sort:newest", 0) for k in ("screenshot", *(f"custom:{k}" for k in masks), "")]
        cases.extend(
            [
                ("custom:photo", "sort:largest", 17),
                ("custom:reports", "sort:name", 29),
                ("custom:photo", "size:>105b", 0),
                ("custom:photo", 'in:"C:/TabBench/report.png/section-0001"', 0),
            ]
        )
        baseline_only = "AF_BENCH_BASELINE" in os.environ
        try:
            with patch.object(search, "_match_glob_candidates", timed):
                for kind, q, offset in cases:
                    args = {"kind": kind, "q": q, "offset": offset}
                    expected = None
                    times = {0: [], 1: []}
                    inside = {0: [], 1: []}
                    for arm in [0, 0, 0, 0] if baseline_only else [0, 0, 1, 1, 0, 0, 1, 1, 0]:
                        os.environ["AUTOFIND_NATIVE_TAB_MASKS"] = str(arm)
                        mask_times.clear()
                        ms, payload = run(args)
                        assert "error" not in payload, payload
                        if expected is None:
                            expected = payload
                            continue
                        assert payload == expected, (kind, q, offset, set(payload))
                        times[arm].append(ms)
                        inside[arm].append(sum(mask_times))
                    print(
                        json.dumps(
                            {
                                "kind": kind,
                                "q": q,
                                "offset": offset,
                                "total": expected.get("total"),
                                "http_ms": {
                                    k: round(statistics.median(v), 3) for k, v in times.items() if v
                                },
                                "mask_ms": {
                                    k: round(statistics.median(v), 3)
                                    for k, v in inside.items()
                                    if v
                                },
                            }
                        ),
                        flush=True,
                    )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            if api.STATE.mcp is not None:
                api.STATE.mcp.close()
                api.STATE.mcp = None
            api.close_write_store()
            api.STATE.read_stores.close_all()
            nameindex.NAME_CACHE.clear()


if __name__ == "__main__":
    main()
