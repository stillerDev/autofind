from unittest.mock import patch

import pytest

from core import packed_content, search, vault
from core.embed import HashingEmbedder
from core.query import understand
from core.store import Store


@pytest.fixture
def stores(tmp_path, monkeypatch):
    vault.install(None)  # isolate the explicitly unsealed synthetic profile
    monkeypatch.setenv("AUTOFIND_CONTENT_RECALL", "1")
    e = HashingEmbedder()
    p = tmp_path / "index.db"
    w = Store(p, e.name, e.dim)
    rows = [
        ("a.txt", 170, "invoice alpha then beta"),
        ("b.txt", 171, "invoice beta then alpha"),
        ("c.txt", 172, "invoice alpha beta"),
        ("d.txt", 173, "contract alpha beta"),
        ("e.txt", 100, "invoice alpha beta"),
        ("f.txt", 174, "Nothing relevant"),
    ]
    ids = []
    for i, (name, size, txt) in enumerate(rows):
        fid = w.upsert_file(str(tmp_path / name), size, i, f"sha{i}", "text")
        # Separate chunks force document-level phrase verification.
        split = len(txt) // 2
        w.replace_chunks(fid, txt, [(0, split), (split, len(txt) - split)])
        ids.append(fid)
    w.commit()
    r = Store(p, e.name, e.dim, readonly=True, ram_bm25=False)
    yield r, w, ids, e
    r.close()
    w.close()


def expected(r, q):
    p = understand(q)
    eligible = {
        int(x[0]): x
        for x in r.conn.execute("SELECT id,path,kind,size,mtime FROM files")
        if p.matches(x["path"], x["kind"], x["size"], x["mtime"])
    }
    verify = search._text_filter(p)
    return {fid for fid, txt in r.iter_file_texts(eligible) if verify(txt, eligible[fid]["path"])}


def test_recovery_exact_totals_facets_pagination_and_order(stores, monkeypatch):
    r, _w, _ids, e = stores
    for q in [
        "content:voice size:>169b",
        "content:invoice size:>169b",
        'content:"alpha beta" size:>169b',
        "content:missingword size:>169b",
        "content:voice size:>169b ext:txt",
    ]:
        truth = expected(r, q)
        monkeypatch.setenv("AUTOFIND_CONTENT_RECALL", "0")
        old = search.search_page(r, e, q, limit=20, group=False)
        monkeypatch.setenv("AUTOFIND_CONTENT_RECALL", "1")
        page = search.search_page(r, e, q, limit=20, group=False)
        assert page.total == len(truth)
        assert {h.file_id for h in page.hits} == truth
        assert [h.file_id for h in page.hits[: len(old.hits)]] == [h.file_id for h in old.hits]
        assert page.facets == ({"text": len(truth)} if truth else {})
        for sort in ["name", "newest", "largest"]:
            full = search.search_page(r, e, q, limit=20, sort=sort, group=False)
            first = search.search_page(r, e, q, limit=2, sort=sort, group=False)
            tail = search.search_page(r, e, q, limit=20, offset=2, sort=sort, group=False)
            assert [h.file_id for h in first.hits + tail.hits] == [h.file_id for h in full.hits]
            assert full.total == len(truth)


def test_budget_legacy_and_sealed_fallback(stores, monkeypatch):
    r, w, ids, _e = stores
    p = understand("content:voice size:>169b")

    def supplement():
        return search._supplement_exact_content(r, p, [], {}, "best", None, doc_dates=False)

    assert len(supplement()[0]) == 3
    with monkeypatch.context() as m:
        m.setattr(search, "CONTENT_RECALL_FILES", 1)
        assert supplement() == ([], {})
    with monkeypatch.context() as m:
        m.setattr(search, "CONTENT_RECALL_CHARS", 1)
        assert supplement() == ([], {})
    with monkeypatch.context() as m:
        m.setattr(search, "CONTENT_RECALL_COMPRESSED", 1)
        assert supplement() == ([], {})
    # Current decoder must reject unsupported legacy before returning partial results.
    w.conn.execute(
        "UPDATE file_texts SET block_size=0 WHERE hash=(SELECT text_hash FROM files WHERE id=?)",
        (ids[1],),
    )
    w.commit()
    assert supplement() == ([], {})
    w.set_meta("sealed", "1")
    w.commit()
    with patch.object(packed_content, "decode", side_effect=AssertionError("sealed data decoded")):
        assert supplement() == ([], {})
    w.set_meta("sealed", "0")
    w.commit()
    assert not r.conn.in_transaction


def test_concurrent_external_edit_during_scan(stores, monkeypatch):
    r, w, ids, _e = stores
    p = understand("content:voice size:>169b")
    orig = packed_content.decode
    calls = 0

    def raced(row):
        nonlocal calls
        calls += 1
        if calls == 2:
            w.replace_chunks(ids[0], "new content")
            w.commit()
        return orig(row)

    with monkeypatch.context() as m:
        m.setattr(packed_content, "decode", raced)
        assert search._supplement_exact_content(r, p, [], {}, "best", None, doc_dates=False) == (
            [],
            {},
        )
    extras, _ = search._supplement_exact_content(r, p, [], {}, "best", None, doc_dates=False)
    assert {h.file_id for h in extras} == {ids[1], ids[2]}
    assert not r.conn.in_transaction


def test_excludes_general_rank_phrase_without_words_and_docdates(stores):
    r, _w, _ids, _e = stores
    for q in [
        "invoice size:>169b",
        "content:voice",
        'content:"!!!" size:>169b',
        "content:voice in:C:/ size:>169b",
        "content:invoice -content:invoice size:>169b",
        'content:"alpha beta" -content:"alpha beta" size:>169b',
    ]:
        p = understand(q)
        with patch.object(packed_content, "decode", side_effect=AssertionError("ineligible query")):
            assert search._supplement_exact_content(
                r, p, [], {}, "best", None, doc_dates=False
            ) == ([], {})
    p = understand("content:voice size:>169b")
    assert search._supplement_exact_content(r, p, [], {}, "best", None, doc_dates=True) == ([], {})

def test_overwide_scope_exits_before_text_access(stores, monkeypatch):
    r, _w, _ids, _e = stores
    query = understand("content:voice size:>169b")
    statements = []
    r.conn.set_trace_callback(statements.append)
    monkeypatch.setattr(search, "CONTENT_RECALL_FILES", 1)
    try:
        assert search._supplement_exact_content(
            r, query, [], {}, "best", None, doc_dates=False
        ) == ([], {})
    finally:
        r.conn.set_trace_callback(None)
    assert not any("file_texts" in sql.lower() for sql in statements)
    assert not r.conn.in_transaction


def test_overbudget_later_document_never_returns_partial_recall(stores, monkeypatch):
    r, _w, _ids, _e = stores
    query = understand("content:voice size:>169b")
    # Aggregate budget preflight still rejects without decoding any row.
    monkeypatch.setattr(search, "CONTENT_RECALL_CHARS", 25)
    with patch.object(packed_content, "decode", wraps=packed_content.decode) as decode:
        assert search._supplement_exact_content(
            r, query, [], {}, "best", None, doc_dates=False
        ) == ([], {})
        assert decode.call_count == 0
    assert not r.conn.in_transaction


def test_oversized_individual_blob_never_decoded(stores, monkeypatch):
    r, _w, _ids, _e = stores
    query = understand("content:voice size:>169b")
    monkeypatch.setattr(packed_content, "MAX_COMPRESSED", 1)
    with patch.object(packed_content, "decode", side_effect=AssertionError("oversized blob decoded")):
        assert search._supplement_exact_content(
            r, query, [], {}, "best", None, doc_dates=False
        ) == ([], {})
    assert not r.conn.in_transaction

def test_broad_backing_count_confirmed_against_canonical_view(stores, monkeypatch):
    r, w, ids, _e = stores
    query = understand("content:voice size:>169b")
    # Simulate externally damaged directory references. An orphan backing
    # row must not trigger the cap when the canonical view is within budget.
    w.conn.execute("PRAGMA foreign_keys=OFF")
    w.conn.execute(
        "INSERT INTO file_rows(dir_id,name,size,mtime,sha256,kind,indexed_at) "
        "VALUES(999999,'orphan.txt',170,1,x'01','text',0)"
    )
    w.commit()
    assert w.conn.execute("SELECT COUNT(*) FROM file_rows WHERE size>169").fetchone()[0] == 6
    assert w.conn.execute("SELECT COUNT(*) FROM files WHERE size>169").fetchone()[0] == 5
    monkeypatch.setattr(search, "CONTENT_RECALL_FILES", 5)
    extras, _ = search._supplement_exact_content(
        r, query, [], {}, "best", None, doc_dates=False
    )
    assert {hit.file_id for hit in extras} == set(ids[:3])
    assert not r.conn.in_transaction
