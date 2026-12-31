"""Opt-in low-memory name index: exact sort and greedy scorer parity."""

import random

import numpy as np
import pytest

from core import nameindex
from core.embed import HashingEmbedder
from core.search import search_page
from core.store import Store


def rows_for(names, times=None):
    if times is None:
        times = [1] * len(names)
    return [
        {"id": i + 1, "name": name, "path": f"C:/Docs/{i % 7}/{name}",
         "char_mask": 1 if any(0xD800 <= ord(c) <= 0xDFFF for c in name) else 0, "kind": "text", "size": i, "mtime": times[i]}
        for i, name in enumerate(names)
    ]


@pytest.mark.parametrize("times_kind", ["unique", "tied", "all_equal", "nonfinite"])
def test_sort_order_remains_exact_without_decoded_views(monkeypatch, times_kind):
    names = ["a.txt", "a.txt", "A.txt", "Z.txt", "ß.txt", "İ.txt",
             "Σ.txt", "σ.txt", "ς.txt", "Ж.txt", "文件.txt", "😀.txt", "\ud800.txt"]
    names = names * 90
    rng = random.Random(2027)
    rng.shuffle(names)
    if times_kind == "unique":
        times = rng.sample(range(len(names)), k=len(names))
    elif times_kind == "tied":
        times = [i // 3 for i in range(len(names))]
        rng.shuffle(times)
    elif times_kind == "nonfinite":
        times = [float("inf")] + [1.0] * (len(names) - 2) + [float("-inf")]
    else:
        times = [1] * len(names)
    rows = rows_for(names, times)
    monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "0")
    baseline = nameindex.NameIndex.from_rows(rows)
    expected_name = list(baseline.name_order)
    expected_time = list(baseline.newest_order)
    expected_times = baseline.newest_times.copy()
    monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "1")
    index = nameindex.NameIndex.from_rows(rows)
    assert list(index.name_order) == expected_name
    assert list(index.newest_order) == expected_time
    np.testing.assert_array_equal(index.newest_times, expected_times)
    assert index._names_view is None
    assert index._paths_view is None
    assert index.name(0) == names[0]


def test_empty_orders(monkeypatch):
    monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "1")
    index = nameindex.NameIndex.from_rows([])
    assert list(index.name_order) == list(index.newest_order) == []
    assert len(index.newest_times) == 0


def test_streaming_fuzzy_exact_scores_and_rank(monkeypatch):
    rng = random.Random(2027)
    names = ["".join(rng.choices("ab cd-_123Ж", k=rng.randrange(1, 120)))
             for _ in range(600)]
    names += ["ab." * 70, "ab" * 70, "a b" * 70]
    index = nameindex.NameIndex.from_rows(rows_for(names))
    positions = np.arange(len(names), dtype=np.int64)
    queries = ["a", "ab", "ba", "ab" * 40, "abc12", "----", "a b", "zzzz",
               "12", "a_1", "ab" * 100]
    queries += ["".join(rng.choices("ab cd-_123", k=rng.randrange(2, 22))) for _ in range(50)]
    for q in queries:
        for subset in (positions, positions[::3], positions[:0]):
            monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "0")
            p0, s0 = index._vectorised_scores(q, subset)
            monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "1")
            p1, s1 = index._vectorised_scores(q, subset)
            np.testing.assert_array_equal(p0, p1)
            np.testing.assert_array_equal(s0, s1)
        monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "0")
        expected = index.search(q, 20)
        monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "1")
        assert index.search(q, 20) == expected


def test_actual_listing_page_parity(tmp_path, monkeypatch):
    monkeypatch.setattr(nameindex, "MMAP_MIN_FILES", 1)
    e = HashingEmbedder()
    try:
        with Store(tmp_path / "index.db", e.name, e.dim, ram_bm25=False) as store:
            for i in range(180):
                store.upsert_file(str(tmp_path / f"part{i % 3}" / f"Ж{i}.txt"),
                                  i + 1, i // 4, str(i), "text")
            store.commit()
            cases = [("", "newest"), ("", "name"), ("type:text", "name"),
                     ("size:>100b", "newest"), ("modified:>1970-01-01", "newest")]
            def pages():
                out = []
                for query, sort in cases:
                    p = search_page(store, e, query, sort=sort, limit=10,
                                    offset=3, group=False)
                    out.append((p.total, p.facets, [h.file_id for h in p.hits]))
                return out
            monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "0")
            expected = pages()
            nameindex.NAME_CACHE.clear()
            monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "1")
            assert pages() == expected
            index = nameindex.load(store)
            assert index._names_view is None and index._paths_view is None
            del index
    finally:
        nameindex.NAME_CACHE.clear()
