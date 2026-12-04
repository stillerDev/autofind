"""Generate a synthetic corpus for scale benchmarks.

Real 1M-file folders are not shippable, so the benchmark uses a deterministic
tree instead: same seed, same content, same file count on every machine. The
mix is deliberately boring (small text files, a few extensions, some Cyrillic)
because the cost we measure is per-file overhead, not parsing.

Usage:
    python tools/make_corpus.py --root D:/corpus-1m --files 1000000
"""

from __future__ import annotations

import argparse
import random
import time
from pathlib import Path

WORDS = (
    "budget report invoice contract search index vector cache window hotkey "
    "release review patch deploy server client socket thread queue buffer "
    "отчёт бюджет договор поиск индекс кэш окно релиз проверка сервер"
).split()

EXTENSIONS = (".txt", ".md", ".py", ".json", ".csv", ".log")

# Bodies sit around 200 bytes on purpose: the indexer's default
# `min_file_bytes` is 32, so a corpus of 15-byte stubs would silently measure
# a fraction of the files it claims to contain.
TEMPLATES = {
    ".py": (
        "def handler_{n}(payload):\n"
        "    \"\"\"Handle the {word} payload for shard {n}.\"\"\"\n"
        "    value = payload.get('{word}', {n})\n"
        "    return {{'id': {n}, 'tag': '{other}', 'value': value}}\n"
    ),
    ".md": (
        "# {word} {n}\n\n"
        "Notes about {word} and the {other} workflow, written for shard {n}.\n"
        "The same paragraph repeats with different identifiers so the file is\n"
        "long enough to index and boring enough to parse quickly.\n"
    ),
    ".json": (
        '{{"id": {n}, "tag": "{word}", "other": "{other}", "ok": true,\n'
        '  "note": "synthetic record {n} for the scale benchmark"}}\n'
    ),
    ".csv": (
        "id,tag,other,value,note\n"
        "{n},{word},{other},{n},synthetic record for the scale benchmark\n"
    ),
    ".log": (
        "{n} INFO {word} finished in {n} ms while handling {other}\n"
        "{n} INFO shard {n} flushed and the {word} queue is empty\n"
    ),
    ".txt": (
        "{word} {other} {n}\n"
        "A short synthetic document about {word}, numbered {n}, used to measure\n"
        "per-file indexing overhead on a large corpus.\n"
    ),
}


def build(root: Path, files: int, per_dir: int, seed: int) -> float:
    """Write `files` files under `root`, `per_dir` per folder. Returns seconds."""
    rng = random.Random(seed)
    started = time.perf_counter()
    written = 0
    shard = 0
    directory = root
    while written < files:
        if written % per_dir == 0:
            directory = root / f"shard{shard // 1000:04d}" / f"part{shard % 1000:03d}"
            directory.mkdir(parents=True, exist_ok=True)
            shard += 1
        word = WORDS[rng.randrange(len(WORDS))]
        other = WORDS[rng.randrange(len(WORDS))]
        ext = EXTENSIONS[rng.randrange(len(EXTENSIONS))]
        body = TEMPLATES[ext].format(n=written, word=word, other=other)
        (directory / f"file{written:07d}{ext}").write_text(body, encoding="utf-8")
        written += 1
    return time.perf_counter() - started


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--files", type=int, default=100_000)
    parser.add_argument("--per-dir", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    if args.files <= 0:
        parser.error("--files must be positive")
    if args.per_dir <= 0:
        parser.error("--per-dir must be positive")

    args.root.mkdir(parents=True, exist_ok=True)
    seconds = build(args.root, args.files, args.per_dir, args.seed)
    rate = args.files / seconds if seconds else 0.0
    print(f"wrote {args.files} files under {args.root} in {seconds:.1f}s ({rate:,.0f}/s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
