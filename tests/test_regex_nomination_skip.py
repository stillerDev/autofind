"""Regex chunk skips must preserve every original match-to-span choice."""

import re
from bisect import bisect_right

from core import store as mod
from core.embed import HashingEmbedder
from core.store import Store


def _original(store, rx, limit):
    out = []
    scanned = 0
    for file_id, text in store._regex_documents():
        if not text:
            continue
        scanned += len(text)
        if scanned > mod.MAX_REGEX_SCAN_BYTES:
            break
        rows = None
        for match in rx.finditer(text):
            if rows is None:
                rows = store.conn.execute(
                    "SELECT c.id,c.ord,c.start,c.len,f.id AS file_id,f.path,f.kind,f.size,f.mtime "
                    "FROM chunks c JOIN files f ON f.id=c.file_id WHERE c.file_id=? ORDER BY c.ord",
                    (file_id,),
                ).fetchall()
                if not rows:
                    break
                starts = [int(row["start"]) for row in rows]
                seen = set()
            index = max(0, bisect_right(starts, match.start()) - 1)
            row = rows[index]
            start = int(row["start"])
            if match.start() >= start + int(row["len"]):
                continue
            cid = int(row["id"])
            if cid in seen:
                continue
            seen.add(cid)
            out.append({
                "id": cid, "ord": int(row["ord"]), "text": text[start:start + int(row["len"])],
                "file_id": int(row["file_id"]), "path": row["path"], "kind": row["kind"],
                "size": int(row["size"]), "mtime": float(row["mtime"]),
            })
            if len(out) >= limit:
                return out
    return out


def test_regex_duplicate_nomination_suffix_matches_original(tmp_path, monkeypatch):
    e = HashingEmbedder()
    text = "abc abc xabc abc " * 20
    spans = [
        [(0, len(text))],               # ordinary single chunk, repeated text
        [(0, 60), (40, 100), (100, 140)],  # overlap
        [(0, 10), (40, 80), (100, 120)],   # gaps and trailing text
        [(0, 20), (0, 60), (60, 120)],     # equal starts
        [(40, 80), (0, 50), (100, 120)],   # legacy unsorted starts
        [(30, 60), (80, 120)],            # pre-start matches
    ]
    with Store(tmp_path / "regex.db", e.name, e.dim, ram_bm25=False) as store:
        for i, layout in enumerate(spans):
            fid = store.upsert_file(str(tmp_path / f"doc{i}.txt"), len(text), i, str(i), "text")
            # Write valid indexed chunks, then emulate persisted span layouts.
            store.replace_chunks(fid, text, [(i, i + 1) for i in range(len(layout))])
            for ord_, (start, end) in enumerate(layout):
                store.conn.execute(
                    "UPDATE chunks SET start=?,len=? WHERE file_id=? AND ord=?",
                    (start, end - start, fid, ord_),
                )
        store.commit()
        patterns = [r"abc", r"\b", r"(?=abc)", r"abc|bc", r"(?<=a)b",
                    r"^", r"$", r".", r"a.*?c", r"\w+", r"missing"]
        for budget in (100, 750, 100000):
            monkeypatch.setattr(mod, "MAX_REGEX_SCAN_BYTES", budget)
            for pattern in patterns:
                rx = re.compile(pattern)
                for limit in (0, 1, 4, 17, 200):
                    assert store._match_regex_chunks(rx, limit) == _original(store, rx, limit)
