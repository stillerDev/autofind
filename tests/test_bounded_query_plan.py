from unittest.mock import patch

import numpy as np
import pytest

from core import filevec, search, search_plan
from core.embed import HashingEmbedder
from core.query import understand
from core.store import Store


@pytest.fixture
def stores(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_QUERY_PLAN", "1")
    monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "1")
    monkeypatch.setenv("AUTOFIND_CONTENT_RECALL", "0")
    e = HashingEmbedder()
    p = tmp_path / "index.db"
    w = Store(p, e.name, e.dim, ram_bm25=False)
    area = tmp_path / "area2"
    expected = []
    # 120 relevant scoped docs; first ten each own 30 chunks so ranking
    # only 200 chunks would hide the tail of the eligible corpus.
    for i in range(120):
        path = area / f"match-{i:03d}.txt"
        fid = w.upsert_file(str(path), 170, i, f"match{i}", "text")
        segment = "needlequalifier repeated "
        if i < 10:
            txt = segment * 30
            spans = [(j * len(segment), (j + 1) * len(segment)) for j in range(30)]
        else:
            txt = "needlequalifier unique"
            spans = None
        w.replace_chunks(
            fid,
            txt,
            spans,
            e.encode_query(txt).reshape(1, -1) if spans is None else None,
        )
        expected.append(fid)
    for i in range(230):
        path = tmp_path / "other" / f"out-{i:03d}.txt"
        fid = w.upsert_file(str(path), 100, i, f"outside{i}", "text")
        txt = "needlequalifier needlequalifier needlequalifier"
        w.replace_chunks(fid, txt, vectors=e.encode_query(txt).reshape(1, -1))
    # Path boundary trap and non-evidence vector in the eligible scope.
    sibling = tmp_path / "area2Old" / "sibling.txt"
    fid = w.upsert_file(str(sibling), 100, 1, "sibling", "text")
    w.replace_chunks(fid, "needlequalifier")
    no = w.upsert_file(str(area / "nothing.txt"), 170, 500, "noise", "text")
    w.replace_chunks(
        no, "unrelated", vectors=e.encode_query("needlequalifier").reshape(1, -1)
    )
    w.commit()
    r = Store(p, e.name, e.dim, readonly=True, ram_bm25=False)
    yield r, w, e, area, set(expected), no
    r.close()
    w.close()


def page(r, e, q, *, limit=2000, offset=0):
    return search.search_page(
        r, e, q, limit=limit, offset=offset, group=False, fuzzy_fast=True
    )


def test_scope_content_chunk_crowding_and_page_stability(stores):
    r, _w, e, area, expected, no = stores
    # Full result universe is fixed by plan, not requested page size.
    queries = [
        "needlequalifier size:>169b",
        f'content:needlequalifier in:"{area}"',
        f'needlequalifier in:"{area}"',
    ]
    with patch.object(search.time, "time", return_value=1800000000.0):
        for q in queries:
            p = understand(q)
            plan = search_plan.build(r, p)
            assert plan is not None
            assert plan.file_ids == expected | {no}
            assert len(plan.chunk_files) > 200
            full = page(r, e, q)
            assert {h.file_id for h in full.hits} == expected, (q, full.total)
            assert full.total == 120 and full.facets == {"text": 120}
            parts = []
            for offset in range(0, 120, 23):
                part = page(r, e, q, limit=23, offset=offset)
                assert part.total == 120
                parts.extend(h.file_id for h in part.hits)
            assert parts == [h.file_id for h in full.hits]
            assert len(parts) == len(set(parts))
    assert page(r, e, f'needlequalifier in:"{area}Missing"').total == 0


def test_hash_evidence_no_global_vector_cache_and_vector_oracle(stores, monkeypatch):
    r, _w, e, _area, _expected, no = stores
    p = understand("needlequalifier size:>169b")
    plan = search_plan.build(r, p)
    assert plan is not None
    ids, bits = r.packed_index()
    v = e.encode_query("needlequalifier")
    allowed = np.isin(ids, list(plan.file_ids))
    oracle = {
        int(i): float(score)
        for i, score in zip(
            ids[allowed], filevec.lut_scores(bits[allowed], v), strict=True
        )
    }
    with monkeypatch.context() as m:
        m.setattr(
            r, "packed_index", lambda: pytest.fail("global vector cache not needed")
        )
        m.setattr(
            r, "inram_bm25", lambda *a, **k: pytest.fail("global BM25 not needed")
        )
        scores = search_plan._scoped_vectors(
            r, e, "needlequalifier", plan.file_ids, len(plan.file_ids)
        )
        assert dict(scores) == oracle
        retrieved = search_plan.execute(
            plan, r, e, p.text, p.text, 200, search.build_match_query(p.text)
        )
        evidence = {plan.chunk_files[chunk] for chunk, _s in retrieved.lexical} | {
            fid for fid, _s in retrieved.fuzzy
        }
        assert {fid for fid, _s in retrieved.vector} <= evidence
        assert no not in evidence


def test_scope_caps_sealed_and_unsupported(stores, monkeypatch):
    r, w, _e, area, _expected, _no = stores
    p = understand("needlequalifier size:>169b")
    assert search_plan.build(r, p) is not None
    with monkeypatch.context() as m:
        m.setattr(search_plan, "MAX_FILES", 10)
        assert search_plan.build(r, p) is None
    with monkeypatch.context() as m:
        m.setattr(search_plan, "MAX_CHUNKS", 10)
        assert search_plan.build(r, p) is None
    with monkeypatch.context() as m:
        m.setattr(search_plan, "MAX_DIRS", 1)
        assert (
            search_plan.build(r, understand(f'content:needlequalifier in:"{area}"'))
            is None
        )
    with monkeypatch.context() as m:
        m.setattr(search_plan, "MAX_CONTENT_CHARS", 10)
        assert (
            search_plan.build(r, understand(f'content:needlequalifier in:"{area}"'))
            is None
        )
    w.set_meta("sealed", "1")
    w.commit()
    assert search_plan.build(r, p) is None
    w.set_meta("sealed", "0")
    w.commit()
    assert search_plan.build(w, p) is None
    for q in [
        "needlequalifier",
        "needlequalifier ext:txt",
        '"needlequalifier x" size:>169b',
        "content:needlequalifier -content:needlequalifier size:>169b",
    ]:
        assert not search_plan.supports(
            understand(q),
            doc_dates=False,
            channels=["bm25", "fuzzy", "vector"],
            fuzzy_fast=True,
            deferred=True,
        )


def test_thin_multiword_fallback_and_external_commit_retry(stores, monkeypatch):
    r, w, e, _area, expected, _no = stores
    q = "needlequalifier missingword size:>169b"
    with monkeypatch.context() as m:
        m.setenv("AUTOFIND_QUERY_PLAN", "0")
        legacy = page(r, e, q)
    planned = page(r, e, q)
    assert [h.file_id for h in planned.hits] == [h.file_id for h in legacy.hits]
    # Concurrent external change invalidates the plan; retry old execution
    # instead of serving a result with an out-of-scope candidate.
    original = search_plan.execute
    calls = []

    def changed(*args, **kwargs):
        ret = original(*args, **kwargs)
        calls.append(1)
        w.conn.execute("UPDATE file_rows SET size=1 WHERE id=?", (min(expected),))
        w.commit()
        return ret

    with monkeypatch.context() as m:
        m.setattr(search_plan, "execute", changed)
        raced = page(r, e, "needlequalifier size:>169b")
    assert len(calls) == 1
    with monkeypatch.context() as m:
        m.setenv("AUTOFIND_QUERY_PLAN", "0")
        legacy = page(r, e, "needlequalifier size:>169b")
    assert [h.file_id for h in raced.hits] == [h.file_id for h in legacy.hits]
    assert raced.facets == legacy.facets
    assert min(expected) not in {h.file_id for h in raced.hits}


def test_grouped_page_universe_stable_at_window_boundary(stores, monkeypatch):
    r, w, e, area, _expected, _no = stores
    # Same basename and content in separate dirs -> a single grouped result.
    for i in range(12):
        fid = w.upsert_file(
            str(area / f"copy{i}" / "same.txt"), 170, 800 + i, "samehash", "text"
        )
        w.replace_chunks(fid, "needlequalifier unique")
    w.commit()
    monkeypatch.setattr(search, "GROUP_WINDOW", 3)
    q = "needlequalifier size:>169b"
    with patch.object(search.time, "time", return_value=1800000000.0):
        full = search.search_page(r, e, q, limit=2000, group=True, fuzzy_fast=True)
        assert full.total == 121
        actual = []
        for offset in range(0, full.total, 7):
            part = search.search_page(
                r, e, q, limit=7, offset=offset, group=True, fuzzy_fast=True
            )
            assert part.total == full.total
            actual.extend(h.file_id for h in part.hits)
        assert actual == [h.file_id for h in full.hits]
