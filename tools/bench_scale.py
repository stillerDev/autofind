"""Index a corpus and report throughput, index size and peak memory.

Prints one JSON line so the number can be quoted in a report without
transcribing it by hand.

Usage:
    python tools/bench_scale.py --root D:/corpus-1m --home D:/af-home-1m
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
import tracemalloc
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config import IndexConfig  # noqa: E402
from core.embed import get_embedder  # noqa: E402
from core.indexer import run_index  # noqa: E402
from core.store import Store  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--embedder", default=None)
    parser.add_argument("--fresh", action="store_true", help="delete the index first")
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument(
        "--memory",
        action="store_true",
        help="trace Python allocations (accurate peak, but slows indexing down)",
    )
    args = parser.parse_args()

    if not args.root.is_dir():
        parser.error(f"corpus not found: {args.root}")
    if args.fresh and args.home.exists():
        shutil.rmtree(args.home)

    config = IndexConfig(home=args.home)
    config.home.mkdir(parents=True, exist_ok=True)
    embedder = get_embedder(args.embedder, config.model_dir)
    store = Store(config.db_path, embedder.name, embedder.dim)
    try:
        if args.memory:
            tracemalloc.start()
        started = time.perf_counter()
        stats = run_index([args.root], config, store, embedder, workers=args.workers)
        elapsed = time.perf_counter() - started
        peak = 0
        if args.memory:
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        size = config.db_path.stat().st_size if config.db_path.exists() else 0
    finally:
        store.close()

    indexed = stats.indexed or 1
    payload = {
        "files_scanned": stats.scanned,
        "files_indexed": stats.indexed,
        "failed": stats.failed,
        "seconds": round(elapsed, 1),
        "files_per_second": round(stats.indexed / elapsed) if elapsed else 0,
        "index_mb": round(size / (1 << 20), 1),
        "bytes_per_file": round(size / indexed),
        "python_peak_mb": round(peak / (1 << 20), 1) if args.memory else None,
        "embedder": embedder.name,
        "timings": {key: round(value, 1) for key, value in stats.timings.items()},
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
