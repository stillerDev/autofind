from unittest.mock import patch

import numpy as np

from core import nameindex, search
from core.embed import HashingEmbedder
from core.query import ParsedQuery, parse
from core.store import Store, basename


def test_packed_negative_regex_matches_canonical_path_predicate():
    paths = [
        "C:/invoice/report.txt", "C:/folder/Invoice.txt",
        "C:/folder/\u212ailo.txt", "C:/folder/\u0130stanbul.txt",
        "C:/folder/\u0131.txt", "C:/folder/\u017f.txt",
        "C:/folder/\u043e\u0442\u0447\u0435\u0442.txt", "C:/dir/line\nbreak.txt",
        "C:/folder/invoice\x00other.txt", "C:/folder/a.txt\x00",
    ] * 32
    names = [basename(path) for path in paths]
    index = nameindex.NameIndex(
        np.arange(len(paths)), np.zeros(len(paths), dtype=np.int64),
        names, [name.lower() for name in names], paths, ["text"] * len(paths),
        np.ones(len(paths), dtype=np.int64), np.ones(len(paths)),
    )
    for patterns in (
        ["invoice"], ["report.*txt"], ["[a-z]"], ["kilo"], ["istanbul"],
        ["\u043e\u0442\u0447\u0435\u0442"], ["a\\x00"], [""], [r"\.txt$"],
        ["["], ["(a+)+$"], ["a", "missingzz"], ["line.break"],
    ):
        parsed = ParsedQuery(not_regexes=patterns)
        matched = np.arange(len(paths)) % 3 != 0
        expected = matched.copy()
        for position in np.flatnonzero(matched):
            expected[position] = parsed.matches(index.path(int(position)), "text", 1, 1)
        search._exclude_path_regexes(index, matched, patterns)
        assert np.array_equal(matched, expected), patterns
    assert index._paths_view is None
    matched = np.ones(len(index), dtype=bool)
    with patch.object(search.re, "compile", side_effect=AssertionError("unsafe regex compiled")):
        search._exclude_path_regexes(index, matched, ["(a+)+$"])
    assert matched.all()


def test_negative_regex_listing_keeps_path_content_case_and_paging(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        ids = []
        for i in range(650):
            name = ("Invoice.txt", "report.txt", "other.txt", "\u212ailo.txt",
                    "\u043e\u0442\u0447\u0435\u0442.txt")[i % 5]
            path = str(tmp_path / str(i) / name)
            fid = w.upsert_file(path, 100 + i % 4, i % 9, f"h{i % 31}", "text")
            ids.append(fid)
            if i % 3 == 0:
                w.replace_chunks(fid, "secret text invoice 123")
            elif i % 3 == 1:
                w.replace_chunks(fid, "SECRET TEXT INVOICE 123")
            if i % 13 == 0:
                w.record_open(fid)
                w.set_pin(fid, True)
        w.commit()
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
        page = search.search_page(r, e, '-re:"secret"', group=False, limit=700)
        got = {hit.file_id for hit in page.hits}
        assert ids[0] not in got and ids[1] in got and ids[2] in got
        assert nameindex.load(r)._paths_view is None
        queries = (
            '-re:"invoice"', '-re:"secret"', '-re:"(?i)secret"', '-re:"kilo"',
            '-re:"\\d{3}"', '-re:"report.*txt"', '-re:"["', '-re:"(a+)+$"',
            '-re:"secret" -re:"report"', '-re:"invoice" -content:secret',
            'name:report -re:"secret"', 'size:>101b -re:"invoice"',
            '-re:"^$"',
        )
        for query in queries:
            for sort in ("name", "newest", "oldest", "largest", "best"):
                for group, offset in ((True, 0), (False, 50), (True, 520)):
                    kwargs = {"group": group, "sort": sort, "offset": offset, "limit": 7}
                    with patch.object(search, "_simple_index_filters", return_value=False):
                        expected = search.search_page(r, e, query, **kwargs)
                    assert search.search_page(r, e, query, **kwargs) == expected
        parsed = parse("sort:newest")
        parsed.not_regexes = [""]
        assert search.search_page(r, e, "sort:newest", parsed=parsed).total == 0
    nameindex.NAME_CACHE.clear()
