from unittest.mock import patch

import numpy as np

from core import nameindex, search
from core.embed import HashingEmbedder
from core.store import Store


def test_basename_mask_oracle():
    paths = [
        "C:/invoice/final.txt",
        "C:/folder/invoice.txt",
        "C:\\folder\\Invoice-final.txt",
        "C:/folder/\u039f\u03a3.txt",
        "C:/folder/\u0130stanbul.txt",
        "C:/bad\x00dir/other.txt",
        "C:/folder/invoice\x00test.log",
        "C:/a/b/a.txt",
        "C:/folder/abcabc.txt",
        "C:/folder/\u0442\u0435\u0441\u0442.dat",
    ]
    names = [p.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] for p in paths]
    ni = nameindex.NameIndex(
        np.arange(len(paths)),
        np.zeros(len(paths), dtype=np.int64),
        names,
        [n.lower() for n in names],
        paths,
        ["text"] * len(paths),
        np.ones(len(paths), dtype=np.int64),
        np.ones(len(paths)),
    )
    for needle in [
        "invoice",
        "INVOICE",
        "\u03bf\u03c2",
        "i\u0307st",
        "\u0422\u0415\u0421\u0422",
        "a",
        "",
        "/",
        "\\",
        "\0",
        "invoice\0",
        "abc",
        "test",
    ]:
        oracle = [needle.lower() in p.lower().rsplit("\\", 1)[-1].rsplit("/", 1)[-1] for p in paths]
        assert search._basename_mask(ni, needle).tolist() == oracle, needle


def test_full_name_filter_pages(tmp_path):
    e = HashingEmbedder()
    p = tmp_path / "index.db"
    w = Store(p, e.name, e.dim)
    names = [
        "Invoice.txt",
        "invoice.md",
        "report.txt",
        "invoice-final.txt",
        "\u039f\u03a3.txt",
        "\u0130stanbul.txt",
        "\u0442\u0435\u0441\u0442.txt",
        "Invoice.txt",
    ]
    for i, name in enumerate(names):
        fid = w.upsert_file(
            str(tmp_path / ("invoice" if i in (0, 2) else f"folder{i}") / name),
            100 + i,
            i,
            f"sha{i % 7}",
            "text",
        )
        w.replace_chunks(fid, "invoice x")
        if i % 2 == 0:
            w.record_open(fid)
            w.set_pin(fid, True)
    w.commit()
    w.close()
    r = Store(p, e.name, e.dim, readonly=True)
    try:
        queries = [
            "name:invoice",
            "-name:invoice",
            "name:invoice ext:txt",
            "name:invoice name:final",
            "name:invoice modified:>1d",
            "name:invoice size:>103b",
            "name:invoice -content:x",
            "name:/",
            'name:"invoice-final"',
            "name:invoice -name:final",
            "name:report",
            "name:missing",
            "name:\u03bf\u03c2",
            "name:i\u0307st",
            "-name:invoice -content:x",
        ]
        for q in queries:
            for sort in ["name", "newest", "oldest", "largest"]:
                for offset in [0, 1, 4]:
                    for group in [False, True]:
                        with patch.object(search, "_simple_index_filters", return_value=False):
                            old = search.search_page(
                                r, e, q, limit=2, offset=offset, sort=sort, group=group
                            )
                        new = search.search_page(
                            r, e, q, limit=2, offset=offset, sort=sort, group=group
                        )
                        assert old == new, (q, sort, offset, group, old, new)
    finally:
        r.close()


def test_positive_name_fast_listing_keeps_exact_predicate_without_decoded_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        ids = []
        for i in range(600):
            parent = "invoice" if i % 2 else "report"
            name = f"invoice-{i}.txt" if i % 3 == 0 else f"other-{i}.txt"
            ids.append(w.upsert_file(str(tmp_path / parent / name), 100 + i, i, f"h{i}", "text"))
        w.commit()
        with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
            index = nameindex.load(r)
            assert index._paths_view is None
            page = search.search_page(r, e, "name:invoice", limit=600, group=False)
            assert page.total == 200
            assert {hit.file_id for hit in page.hits} == set(ids[::3])
            assert index._paths_view is None
            moved = w.relocate_stale("h1", str(tmp_path / "report" / "invoice-renamed.txt"))
            assert moved == ids[1]
            w.commit()
            page = search.search_page(r, e, "name:invoice", limit=600, group=False)
            assert page.total == 201
            assert ids[1] in {hit.file_id for hit in page.hits}
    nameindex.NAME_CACHE.clear()


def test_sealed_name_predicate_fallback(tmp_path):
    e = HashingEmbedder()
    p = tmp_path / "index.db"
    w = Store(p, e.name, e.dim)
    w.upsert_file(str(tmp_path / "a.txt"), 1, 1, "a", "text")
    w.set_meta("sealed", "1")
    w.commit()
    r = Store(p, e.name, e.dim, readonly=True)
    try:
        with patch.object(search, "_basename_mask", side_effect=AssertionError("sealed fast path")):
            for query in ("-name:z", "name:a", "name:missing"):
                page = search.search_page(r, e, query, group=False)
                assert len(page.hits) == (0 if query == "name:missing" else 1)
    finally:
        r.close()
        w.close()

def test_packed_path_exclusion_matches_lowered_string_oracle():
    paths = [
        "C:/invoice/final.txt", "C:/folder/invoice.txt",
        "C:\\folder\\Invoice-final.txt", "C:/folder/\u039f\u03a3.txt",
        "C:/folder/\u0130stanbul.txt", "C:/bad\x00dir/other.txt",
        "C:/folder/invoice\x00test.log", "C:/a/b/a.txt",
        "C:/folder/abcabc.txt", "C:/folder/\u0442\u0435\u0441\u0442.dat",
        "C:/surrogate/\ud800test.txt", "C:/ends\x00",
    ] * 32
    names = [p.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] for p in paths]
    ni = nameindex.NameIndex(
        np.arange(len(paths)), np.zeros(len(paths), dtype=np.int64),
        names, [n.lower() for n in names], paths, ["text"] * len(paths),
        np.ones(len(paths), dtype=np.int64), np.ones(len(paths)),
    )
    fragments = [
        ["invoice"], ["INVOICE"], ["\u03bf\u03c2"], ["i\u0307st"],
        ["\u0422\u0415\u0421\u0422"], ["a"], [""], ["/"], ["\\"],
        ["\0"], ["invoice\0"], ["abc", "test"], ["test", "invoice", "test"],
        ["\ud800"], ["missing"], ["x" * 5000], ["miss"] * 9,
    ]
    for selected in (np.arange(len(paths)), np.arange(12), np.arange(0, len(paths), 3)):
        for terms in fragments:
            allowed = np.zeros(len(paths), dtype=bool)
            allowed[selected] = True
            expected = allowed.copy()
            for position in selected:
                if any(term.lower() in ni.path(position).lower() for term in terms):
                    expected[position] = False
            search._exclude_path_substrings(ni, allowed, selected, terms)
            assert np.array_equal(allowed, expected), (selected, terms)
    assert ni._paths_view is None
    # An already-resident path list is reused only for narrow matching.
    _ = ni.paths
    allowed = np.ones(len(paths), dtype=bool)
    selected = np.arange(12)
    expected = allowed.copy()
    for pos in selected:
        if "invoice" in ni.path(pos).lower():
            expected[pos] = False
    search._exclude_path_substrings(ni, allowed, selected, ["invoice"])
    assert np.array_equal(allowed, expected)


def test_packed_path_filter_changes_after_relocation(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        ids = []
        for i in range(400):
            directory = "archive" if i % 2 else "work"
            ids.append(w.upsert_file(str(tmp_path / directory / f"name{i}.txt"),
                                     100 + i % 31, i, f"hash{i}", "text"))
        w.commit()
        with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
            for query in ("-path:archive", "-path:ARCHIVE -path:name1", "-path:archive size:>120b"):
                for sort in ("name", "newest", "oldest", "largest"):
                    with patch.object(search, "_simple_index_filters", return_value=False):
                        expected = search.search_page(r, e, query, sort=sort, limit=17, offset=70)
                    actual = search.search_page(r, e, query, sort=sort, limit=17, offset=70)
                    assert actual == expected
            first = search.search_page(r, e, "-path:archive", limit=400, group=False)
            assert first.total == 200 and ids[1] not in {h.file_id for h in first.hits}
            moved = w.relocate_stale("hash1", str(tmp_path / "work" / "renamed.txt"))
            assert moved == ids[1]
            w.commit()
            second = search.search_page(r, e, "-path:archive", limit=400, group=False)
            assert second.total == 201 and ids[1] in {h.file_id for h in second.hits}
    nameindex.NAME_CACHE.clear()

def test_narrow_name_filters_use_exact_canonical_basename_once():
    paths = [
        "C:/invoice/final.txt", "C:/folder/invoice.txt",
        "C:\\folder\\Invoice-final.txt", "C:/folder/\u039f\u03a3.txt",
        "C:/folder/\u0130stanbul.txt", "C:/bad\x00dir/other.txt",
        "C:/folder/invoice\x00test.log", "C:/folder/abcabc.txt",
        "C:/folder/\u0442\u0435\u0441\u0442.dat", "C:/surrogate/\ud800test.txt",
        "C:/ends\x00", "C:/folder/unique-needle.txt",
    ] + [f"C:/folder/ordinary-{i}.txt" for i in range(9000)]
    names = [p.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] for p in paths]
    index = nameindex.NameIndex(
        np.arange(len(paths)), np.zeros(len(paths), dtype=np.int64),
        names, [n.lower() for n in names], paths, ["text"] * len(paths),
        np.ones(len(paths), dtype=np.int64), np.ones(len(paths)),
    )
    cases = (
        (["invoice"], ["final"]), (["invoice", "test"], ["log"]),
        (["\u03bf\u03c2"], []), (["i\u0307st"], []), (["\u0422\u0415\u0421\u0422"], []),
        (["\x00"], []), ([""], ["\ud800"]), (["/"], []), ([], [""]),
        (["txt"], ["invoice", "ordinary"]), (["unique-needle", "txt"], ["missing"]),
    )
    for required, rejected in cases:
        for size in (12, 100):
            eligible = np.arange(len(index)) < size
            expected = []
            for i, allowed in enumerate(eligible):
                base = index.path(i).lower().rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
                expected.append(bool(allowed) and all(f.lower() in base for f in required)
                                and not any(f.lower() in base for f in rejected))
            with patch.object(search, "_basename_mask", side_effect=AssertionError("narrow global scan")):
                search._filter_basename_fragments(index, eligible, required, rejected)
            assert eligible.tolist() == expected
    # A rare first filter narrows the initial whole-index set, so the second
    # and third clauses must not each rescan the entire blob.
    eligible = np.ones(len(index), dtype=bool)
    with patch.object(search, "_basename_mask", wraps=search._basename_mask) as scan:
        search._filter_basename_fragments(index, eligible, ["unique-needle", "txt"], ["missing"])
        assert scan.call_count == 1
    assert np.flatnonzero(eligible).tolist() == [11]
    assert index._paths_view is None



def test_multi_exclusions_subsume_redundant_prefixes_and_narrow_remaining_records():
    paths = [f"C:/Common/long-{i}.txt" for i in range(10000)]
    paths.extend([
        "C:/Commonality/keep.txt", "C:/Other/report.txt", "C:/Other/sub/report.txt",
        "C:/Other/keep.txt", "C:/Other\x00/keep.txt", "C:/Other\x00",
        "C:/Unicode/\u0130stanbul.txt", "C:/Unicode/\u03a3.txt", "C:/last/\ud800test.txt",
    ])
    names = [path.rsplit("/", 1)[-1] for path in paths]
    ni = nameindex.NameIndex(
        np.arange(len(paths)), np.zeros(len(paths), dtype=np.int64), names,
        [name.lower() for name in names], paths, ["text"] * len(paths),
        np.ones(len(paths), dtype=np.int64), np.ones(len(paths)),
    )
    # The first broad exclusion leaves a tiny residual; later predicates
    # must still handle Unicode, embedded NULs, and boundary distinctions.
    for fragments in (("Common/", "report", "report.txt", "missing"),
                      ("missingzz", "missingzz-long"), ("Other\x00", "Other"),
                      ("common/", "i\u0307st", "\ud800test", "\u03c3")):
        matched = np.ones(len(paths), dtype=bool)
        search._exclude_path_substrings(ni, matched, np.arange(len(paths)), fragments)
        expected = [not any(value.lower() in ni.path(i).lower() for value in fragments)
                    for i in range(len(paths))]
        assert matched.tolist() == expected
    for prefixes in (("C:/Common", "C:/Other/sub", "C:/Other"),
                     ("C:/Common", "C:/Commonality", "C:/Common/sub"),
                     ("C:/Other\x00", "C:/Other"), ("C:/Common", "C:/Unicode/\u0130stanbul.txt")):
        matched = np.ones(len(paths), dtype=bool)
        search._exclude_directory_scopes(ni, matched, prefixes)
        normal = [value.lower().rstrip("\\/") for value in prefixes]
        expected = []
        for i in range(len(paths)):
            path = ni.path(i).lower()
            expected.append(not any(path == value or (path.startswith(value) and path[len(value)] in "\\/")
                                    for value in normal if value))
        assert matched.tolist() == expected
