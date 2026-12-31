import difflib
import random

from core.embed import HashingEmbedder
from core.group import group_hits
from core.search import hybrid_search, search_page
from core.store import Store


def _reference(term, words):
    best = None
    for candidate in words:
        if candidate == term:
            return None
        if abs(len(candidate) - len(term)) > 2 or not candidate.isalpha():
            continue
        ratio = difflib.SequenceMatcher(None, term, candidate).ratio()
        if ratio >= 0.8 and (best is None or ratio > best[0]):
            best = (ratio, candidate)
    return best[1] if best else None


def test_typo_bound_preserves_exact_reference(tmp_path):
    rng = random.Random(2026)
    vocabulary = [
        "pr" + "".join(rng.choices("abcdefghijklmnopqrstuvwxyz", k=rng.randrange(3, 9)))
        for _ in range(500)
    ]
    vocabulary += [
        "project",
        "projects",
        "projet",
        "projecc",
        "procect",
        "привет",
        "превет",
        "приветик",
        "првсв",
        "приветы",
    ]
    embedder = HashingEmbedder()
    store = Store(tmp_path / "index.db", embedder.name, embedder.dim)
    try:
        fid = store.upsert_file("C:/docs/vocab.txt", 1, 1, "vocab", "text")
        store.replace_chunks(fid, [" ".join(vocabulary)], None)
        store.commit()
        for term in [
            "projecct",
            "project",
            "projec",
            "prtest",
            "prtestt",
            "превет",
            "привте",
            "превити",
            *vocabulary[::40],
        ]:
            prefix = term[:2]
            words = [
                str(r["term"])
                for r in store.conn.execute(
                    "SELECT term FROM chunks_vocab WHERE term >= ? AND term < ? LIMIT 4000",
                    (prefix, prefix + "\U0010ffff"),
                ).fetchall()
            ]
            assert store._correct_term(term) == _reference(term, words), term
    finally:
        store.close()


def test_negative_filter_prefix_equivalence(tmp_path):
    e = HashingEmbedder()
    s = Store(tmp_path / "index.db", e.name, e.dim)
    try:
        for i in range(90):
            path = (
                f"C:/docs/{'secret' if i % 7 == 0 else 'plain'}/{i:03}.txt"
                if i % 3
                else f"C:/docs/{i:03}.md"
            )
            fid = s.upsert_file(path, i + 1, i + 1, str(i), "text")
            if i % 9 != 0:
                s.replace_chunks(fid, ["seCrEt hidden" if i % 11 == 0 else "public notes"], None)
        s.commit()
        for q in [
            "-secret",
            "-content:secret",
            "ext:txt -secret",
            "ext:txt -content:secret",
            "size:>20b -secret",
        ]:
            for sort in ["name", "newest"]:
                full = hybrid_search(s, e, q, limit=1000, sort=sort)
                for offset in [0, 7, 30]:
                    fast = search_page(s, e, q, limit=12, offset=offset, sort=sort, group=False)
                    assert fast.total == len(full), (q, sort, offset)
                    assert fast.facets == ({"text": len(full)} if full else {})
                    assert [h.file_id for h in fast.hits] == [
                        h.file_id for h in full[offset : offset + 12]
                    ]
    finally:
        s.close()


def test_deep_grouping_has_enough_tail(tmp_path):
    e = HashingEmbedder()
    s = Store(tmp_path / "index.db", e.name, e.dim)
    try:
        for i in range(1400):
            # Hundreds of same-family versions collapse before a deep page.
            filename = f"report_v{i:04}.txt" if i < 600 else f"zz{i:04}unique.txt"
            f = s.upsert_file("C:/docs/" + filename, 1, i + 1, str(i), "text")
            s.replace_chunks(f, ["public data"], None)
        s.commit()
        offset = 520
        limit = 12
        for q in ("ext:txt", "ext:txt -content:secret"):
            full = hybrid_search(s, e, q, limit=2000, sort="name")
            prefix = full[: offset + limit]
            tail = full[offset + limit :]
            expected = [g.representative for g in group_hits(prefix)] + tail
            fast = search_page(s, e, q, limit=limit, offset=offset, sort="name", group=True)
            assert len(expected[offset : offset + limit]) == limit
            assert [h.file_id for h in fast.hits] == [
                h.file_id for h in expected[offset : offset + limit]
            ]
            assert fast.total == len(expected)
    finally:
        s.close()
