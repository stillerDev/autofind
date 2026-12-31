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
