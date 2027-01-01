from pathlib import Path
from unittest.mock import patch

from core.embed import HashingEmbedder
from core.nameindex import NameIndex, search_rows
from core.query import parse
from core.search import hybrid_search, phrase_words_in_order, search_page
from core.store import Store


def _store(tmp_path):
    embedder = HashingEmbedder()
    return Store(tmp_path / 'index.db', embedder.name, embedder.dim), embedder


def _add(store, name, text):
    fid = store.upsert_file(str(Path('C:/docs') / name), 100, 1.0, name, 'text')
    store.replace_chunks(fid, [text], None)
    store.commit()
    return fid


def test_disabled_bm25_channel_is_not_called(tmp_path):
    store, embedder = _store(tmp_path)
    try:
        _add(store, 'document.txt', 'needle')
        with patch.object(store, 'inram_bm25', side_effect=AssertionError('disabled BM25 ran')):
            assert hybrid_search(store, embedder, 'needle', channels=('fuzzy',)) == []
    finally:
        store.close()


def test_unsafe_negated_regex_is_never_run_over_path():
    parsed = parse('-re:"(a+)+$"')
    with patch('core.query.re.search', side_effect=AssertionError('unsafe pattern ran')):
        assert parsed.matches('C:/aaaaaaaa.txt', 'text', 1, 0)


def test_case_insensitive_negative_content(tmp_path):
    store, embedder = _store(tmp_path)
    try:
        _add(store, 'bad.txt', 'TOP SECRET invoice')
        _add(store, 'good.txt', 'normal invoice')
        page = search_page(store, embedder, 'invoice -secret', group=False)
        assert [hit.name for hit in page.hits] == ['good.txt']
        page = search_page(store, embedder, '-content:secret', group=False)
        assert [hit.name for hit in page.hits] == ['good.txt']
    finally:
        store.close()


def test_phrase_must_match_word_prefixes_in_order():
    assert phrase_words_in_order('alphabet better', 'alpha bet')
    assert not phrase_words_in_order('alphabet megabeta', 'alpha beta')
    assert not phrase_words_in_order('alpha beta', 'z beta')


def test_quoted_phrase_facets_count_only_matching_files(tmp_path):
    store, embedder = _store(tmp_path)
    try:
        _add(store, 'good.txt', 'alpha beta')
        _add(store, 'bad.txt', 'beta alpha')
        page = search_page(store, embedder, '"alpha beta"', group=False)
        assert [hit.name for hit in page.hits] == ['good.txt']
        assert page.facets == {'text': 1}
    finally:
        store.close()


def test_content_is_a_filter_not_a_fuzzy_name_match(tmp_path):
    store, embedder = _store(tmp_path)
    try:
        _add(store, 'invoice.txt', 'nothing matching')
        _add(store, 'receipt.txt', 'invoice paid')
        page = search_page(store, embedder, 'invoice content:paid', group=False)
        assert [hit.name for hit in page.hits] == ['receipt.txt']
    finally:
        store.close()


def test_cold_multi_token_name_and_path_matches(tmp_path):
    store, _ = _store(tmp_path)
    try:
        first = _add(store, 'BROWSER_EXTENSION.md', 'text not relevant')
        second = _add(store, 'browser/extension.md', 'text not relevant')
        results = {file_id for file_id, _ in search_rows(store, 'browser extension')}
        assert {first, second} <= results
    finally:
        store.close()


def test_cold_top_k_retains_stable_ties_and_multitoken_path_overrides(tmp_path):
    store, _ = _store(tmp_path)
    try:
        # Distinct directories preserve duplicate basename ties; some name
        # and path matches enter/override the candidate tier after the scan.
        ids = []
        for i in range(160):
            name = "invoice.txt" if i % 2 else "invoice_project.txt"
            path = f"C:/catalog/project/{i:03d}/{name}"
            ids.append(store.upsert_file(path, 100, 1.0, str(i), "text"))
        store.commit()

        for query in ("invoice", "invoice project", "catalog project", "invc", "i"):
            complete = search_rows(store, query, 500)
            assert len(complete) > 80
            for limit in (1, 5, 10, 20, 100):
                assert search_rows(store, query, limit) == complete[:limit]
        assert [file_id for file_id, _ in search_rows(store, "invoice", 5)] == ids[1:10:2]
        # The positional read cursor must not change row_factory on Store.
        assert store.file_by_id(ids[0])["name"] == "invoice_project.txt"
    finally:
        store.close()


def test_cold_multitoken_prefilter_retains_path_boundary_unicode_and_ties(tmp_path):
    from core.nameindex import _score, char_mask

    store, _ = _store(tmp_path)
    try:
        for i, path in enumerate((
            "C:/catalog/border/invoice.txt", "C:/catalog/border/invoice_project.txt",
            "C:/elsewhere/invoice_project.txt", "C:/project/invoice.txt",
            "C:/catalog/\u043f\u0440\u043e\u0435\u043a\u0442/\u043e\u0442\u0447\u0435\u0442_invoice.txt",
            "C:/catalog/project/\u043e\u0442\u0447\u0435\u0442.txt", "C:/other/\u212aILO_report.txt",
            "C:/kilo/\u212aILO_report.txt", "C:/CATALOG/BORDER/invoice.txt",
        )):
            store.upsert_file(path, 100, 1.0, str(i), "text")
        store.commit()

        def canonical(query):
            needle = query.lower()
            mask = char_mask(needle)
            signed = mask - (1 << 64) if mask >= (1 << 63) else mask
            best = {}
            rows = store.conn.execute(
                "SELECT id, name FROM file_rows WHERE (char_mask & ?) = ?", (signed, signed)
            )
            for fid, name in rows:
                score = _score(needle, name.lower())
                if score is not None:
                    best[fid] = score
            tokens = needle.split()
            ascii_tokens = [token for token in tokens if token.isascii()]
            sql = "SELECT id, name, path FROM files"
            if ascii_tokens:
                sql += " WHERE " + " AND ".join("instr(lower(path), ?) > 0" for _ in ascii_tokens)
            for fid, name, path in store.conn.execute(sql, ascii_tokens):
                name, path = name.lower(), path.lower()
                if all(token in name or token in path for token in tokens):
                    score = 200.0 if all(token in name for token in tokens) else 170.0
                    score += 6.0 * sum(token in name for token in tokens)
                    score += 2.0 * sum(token in path for token in tokens)
                    best[fid] = max(score, best.get(fid, 0.0))
            return sorted(best.items(), key=lambda item: item[1], reverse=True)

        for query in ("invoice project", "catalog invoice", "border\\\\invoice txt",
                      "invoice invoice", "project \u043e\u0442\u0447\u0435\u0442",
                      "\u043f\u0440\u043e\u0435\u043a\u0442 \u043e\u0442\u0447\u0435\u0442", "kilo report",
                      "catalog\x00 invoice", "missing invoice"):
            assert search_rows(store, query, 50) == canonical(query)
    finally:
        store.close()


def test_cold_multitoken_legacy_path_surface_fallback():
    import sqlite3
    from types import SimpleNamespace

    from core.nameindex import char_mask

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE file_rows (id INTEGER, name TEXT, char_mask INTEGER)")
        conn.execute("CREATE TABLE files (id INTEGER, name TEXT, path TEXT)")
        conn.execute("INSERT INTO file_rows VALUES (1, 'invoice.txt', ?)", (char_mask("invoice.txt"),))
        conn.execute("INSERT INTO files VALUES (1, 'invoice.txt', 'C:/project/invoice.txt')")
        assert search_rows(SimpleNamespace(conn=conn), "invoice project") == [(1, 180.0)]
    finally:
        conn.close()


def test_fuzzy_worker_is_joined_when_inline_channel_raises(tmp_path):
    import threading
    import time

    import pytest

    store, embedder = _store(tmp_path)
    started, finished = threading.Event(), threading.Event()
    def fuzzy(*args, **kwargs):
        started.set()
        time.sleep(0.03)
        finished.set()
        return []
    def lexical(*args, **kwargs):
        assert started.wait(1)
        raise RuntimeError('simulated lexical failure')
    try:
        with patch('core.search.fuzzy_files', side_effect=fuzzy), patch('core.search.bm25_candidates', side_effect=lexical):
            with pytest.raises(RuntimeError, match='simulated lexical failure'):
                hybrid_search(store, embedder, 'needle')
        assert finished.is_set()
    finally:
        store.close()


def test_warm_name_search_does_not_duplicate_one_file():
    rows = [{'id': 1, 'path': 'C:/docs/aaaaaaaaaa.txt', 'name': 'aaaaaaaaaa.txt', 'char_mask': 0,
                 'kind': 'text', 'size': 1, 'mtime': 1},
            {'id': 2, 'path': 'C:/docs/f-aa.txt', 'name': 'f-aa.txt', 'char_mask': 0,
                 'kind': 'text', 'size': 1, 'mtime': 1}]
    index = NameIndex.from_rows(rows)
    ids = [file_id for file_id, _ in index.search('aa', limit=4)]
    assert sorted(ids) == [1, 2]


def test_exhaustive_search_cant_be_crowded_out_by_chunks(tmp_path):
    store, embedder = _store(tmp_path)
    try:
        fid = store.upsert_file('C:/docs/large.txt', 100, 1, 'large', 'text')
        store.replace_chunks(fid, ['needle needle'] * 80, None)
        _add(store, 'small.txt', 'needle ' + 'ordinary words ' * 60)
        page = search_page(store, embedder, 'needle mode:exhaustive', limit=100, group=False)
        assert {hit.name for hit in page.hits} == {'large.txt', 'small.txt'}
    finally:
        store.close()


def test_quoted_phrase_repeats_and_unicode():
    assert phrase_words_in_order('Мышонок и мышь', 'мыш мыш')
    assert not phrase_words_in_order('Мышонок', 'мыш мыш')
    assert not phrase_words_in_order('мышеловка', 'ловка')


def test_regex_inline_flags_and_unsafe_repeated_alternation(tmp_path):
    from core.store import _regex_is_unsafe

    assert _regex_is_unsafe('(a|aa)+$')
    assert not _regex_is_unsafe('TODO|FIXME')
    store, embedder = _store(tmp_path)
    try:
        _add(store, 'bad.txt', 'TOP SECRET invoice')
        _add(store, 'good.txt', 'ordinary invoice')
        page = search_page(store, embedder, 're:"(?i)secret"', group=False)
        assert [hit.name for hit in page.hits] == ['bad.txt']
    finally:
        store.close()


def test_fusion_ignores_duplicate_channel_entries():
    from core.search_fusion import fuse_ranked_channels

    scores, channels, maximum = fuse_ranked_channels({'fuzzy': [1, 1, 2]}, {1, 2}, {}, 60)
    assert scores == {1: 1 / 61, 2: 1 / 62}
    assert channels == {1: ['fuzzy'], 2: ['fuzzy']}
    assert maximum == 1 / 61



def test_cold_short_literal_proof_preserves_unicode_legacy_and_tie_order():
    import sqlite3
    from types import SimpleNamespace

    from core.nameindex import _score, char_mask

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE file_rows (id INTEGER PRIMARY KEY, name TEXT, char_mask INTEGER)")
        names = ("note.txt", "n_o_t_e.txt", "note-final.txt", "not_e.txt", "report.txt",
                 "key.txt", "\u212aey.txt", "k_e_y.txt", "note\x00tail.txt", "\u03a3note.txt",
                 b"note\xff", "1000.txt", "0100.txt", "0_0_0.txt", "\u0130nvoice.txt")
        rows = []
        for i in range(33000):
            name = names[i % len(names)]
            mask = char_mask(str(name).lower())
            signed = mask - (1 << 64) if mask >= (1 << 63) else mask
            rows.append((i+1, name, signed))
        conn.executemany("INSERT INTO file_rows VALUES(?,?,?)", rows)
        store = SimpleNamespace(conn=conn)
        for needle in ("note", "key", "000", "rp", "txt", "zzzz", "in", "report", "n"):
            mask = char_mask(needle)
            signed = mask - (1 << 64) if mask >= (1 << 63) else mask
            scores = []
            for fid, name in conn.execute("SELECT id,name FROM file_rows WHERE (char_mask & ?) = ?",
                                          (signed, signed)):
                value = _score(needle, str(name).lower())
                if value is not None:
                    scores.append((fid, value))
            scores.sort(key=lambda item: -item[1])
            for limit in (1, 50, 200, 600):
                trace = []
                conn.set_trace_callback(trace.append)
                try:
                    actual = search_rows(store, needle, limit)
                finally:
                    conn.set_trace_callback(None)
                assert actual == scores[:limit]
                if needle == "note" and limit == 50:
                    assert any("SELECT id, name FROM file_rows" in sql and "typeof(name)" in sql
                               for sql in trace)
        # The score bound used to prove the shortcut is conservative even
        # for a maximally long non-literal run separated by one gap.
        for n in range(2, 7):
            value = _score("a" * n, "a" * (n-1) + "_a")
            assert value is not None and value < 120
    finally:
        conn.close()
