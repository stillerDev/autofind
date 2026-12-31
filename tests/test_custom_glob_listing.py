from fnmatch import fnmatchcase
from unittest.mock import patch

import numpy as np

from core import nameindex, search
from core.embed import HashingEmbedder
from core.query import understand
from core.store import Store, basename


def test_packed_globs_match_canonical_basename_oracle():
    paths = [
        "C:/report.txt/other.png", "C:/folder/Report.TXT",
        "C:/folder/archive.tar.gz", "C:/folder/archive.GZ",
        "C:/folder/\u039f\u03a3.txt", "C:/folder/\u0130stanbul.txt",
        "C:/dir.txt\x00more/other.png", "C:/folder/report.txt\x00",
        "C:/folder/report.txt\x00other.png", "C:/folder/line\nbreak.txt",
        "C:/folder/\u043e\u0442\u0447\u0435\u0442.png", "C:/folder/\ud800.txt",
        "C:\\folder\\screenshot.png", "C:/folder/screen shot.png",
    ] * 32
    names = [basename(p) for p in paths]
    index = nameindex.NameIndex(
        np.arange(len(paths)), np.zeros(len(paths), dtype=np.int64),
        names, [name.lower() for name in names], paths, ["text"] * len(paths),
        np.ones(len(paths), dtype=np.int64), np.ones(len(paths)),
    )
    for masks in (
        ["*.txt"], ["*.tar.gz", "*.png"], ["*report*"], ["*report.txt"],
        ["*\u03bf\u03c2*"], ["*i\u0307st*"], ["*\u043e\u0442\u0447\u0435\u0442*"],
        ["*\ud800.txt"], ["*line\nbreak*"], ["*screen shot*", "*screenshot*"],
        ["*.gz", "*archive*", "*.missing"],
    ):
        assert search._simple_glob_masks(masks)
        expected = [
            any(fnmatchcase(basename(index.path(i).lower()), mask) for mask in masks)
            for i in range(len(index))
        ]
        assert search._basename_glob_mask(index, masks).tolist() == expected
    for masks in (["report*"], ["*.TXT"], ["*a?b*"], ["*[ab]*"],
                  ["*a*b"], ["*a\\b"], ["*a\x00b*"], ["*"], ["**"],
                  ["*.txt"] * 33):
        assert not search._simple_glob_masks(masks)


def test_complex_packed_globs_match_canonical_unicode_and_scope():
    paths = [
        "C:/report.txt/other.png", "C:/folder/Report.TXT",
        "C:/folder/archive.tar.gz", "C:/folder/archive.GZ",
        "C:/folder/\u039f\u03a3.txt", "C:/folder/\u0130stanbul.txt",
        "C:/dir.txt\x00more/other.png", "C:/folder/report.txt\x00",
        "C:/folder/report.txt\x00other.png", "C:/folder/line\nbreak.txt",
        "C:/folder/\u043e\u0442\u0447\u0435\u0442.png", "C:/folder/\ud800.txt",
        "C:\\folder\\screenshot.png", "C:/folder/[literal].png",
        "C:/folder/hello-0123.png", "C:/folder/hello-9999.png",
    ] * 32
    names = [basename(p) for p in paths]
    index = nameindex.NameIndex(
        np.arange(len(paths)), np.zeros(len(paths), dtype=np.int64),
        names, [name.lower() for name in names], paths, ["text"] * len(paths),
        np.ones(len(paths), dtype=np.int64), np.ones(len(paths)),
    )
    cases = (
        ["report*"], ["*.TXT"], ["*r?port*"], ["*.gz", "archive.?z"],
        ["hello-[0-3]*.png"], ["hello-[!0-3]*.png"], ["[[]literal[]].png"],
        ["*"], ["**"], ["*a*b"], ["*line?break*"], ["*\x00other.png"],
        ["?\u03c2.txt"], ["i\u0307*"], ["?\u0442\u0447\u0435\u0442*"],
        ["?.txt", "*report*", "hello-[0-9]*.png", "*report.txt", "*.png"],
        ["missing", "dead[", "*?.TXT"], ["*\ud800*"], ["*screenshot*"],
        ["*\\screenshot*"], ["*/other.png"],
    )
    for masks in cases:
        for step in (1, 3, 37):
            admitted = np.arange(len(index)) % step == 0
            expected = [
                bool(admitted[i]) and any(
                    fnmatchcase(basename(index.path(i).lower()), mask) for mask in masks
                )
                for i in range(len(index))
            ]
            search._match_glob_candidates(index, admitted, masks)
            assert admitted.tolist() == expected
    assert index._paths_view is None
    assert not search._bounded_glob_masks(["*"] * 33)
    assert not search._bounded_glob_masks(["*" * 4097])


def test_custom_glob_listing_full_payload_parity(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        for i in range(650):
            name = ("report.tar.gz", "report.txt", "screenshot.png", "other.txt",
                    "\u043e\u0442\u0447\u0435\u0442.png", "other.png")[i % 6]
            kind = "image" if name.endswith(".png") else "text"
            path = str(tmp_path / str(i) / "report.txt" / name)
            fid = w.upsert_file(path, 100 + i % 4, i % 9, f"h{i % 31}", kind)
            if kind == "image":
                w.upsert_image(path, fid, f"img{i}", 200, 300, 100, i % 9, None,
                               None, None, None, i)
            if i % 13 == 0:
                w.record_open(fid)
                w.set_pin(fid, True)
        w.commit()
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
        index = nameindex.load(r)
        parsed = understand("sort:newest")
        parsed.masks = ["*.txt"]
        assert search.search_page(r, e, "sort:newest", parsed=parsed).hits
        assert index._paths_view is None
        cases = (
            ("sort:newest", ["*.txt"]),
            ("sort:newest", ["*.tar.gz", "*.png"]),
            ("size:>101b", ["*report*"]),
            ("name:report", ["*.txt", "*.tar.gz"]),
            ("type:image", ["*screenshot*", "*\u043e\u0442\u0447\u0435\u0442*"]),
            ("modified:>1d", ["*.png"]),
            ("sort:name", ["*.missing"]),
            (f'in:"{tmp_path / "2"}"', ["*screenshot*"]),
            ("sort:newest", ["*.TXT"]),
            ("sort:newest", ["report*"]),
            ("sort:newest", ["*r?port*"]),
            ("sort:newest", ["report.[tg]*"]),
            ("sort:newest", ["*r?port*", "*.png"]),
            ("sort:newest", ["[!a-z]*"]),
            ("sort:newest", ["**"]),
            ("sort:newest", ["*"] * 33),
        )
        for query, masks in cases:
            for sort in ("newest", "oldest", "largest", "name"):
                for group, offset in ((True, 0), (False, 50), (True, 520)):
                    parsed = understand(query)
                    parsed.masks = masks
                    kwargs = {"parsed": parsed, "sort": sort, "group": group,
                              "offset": offset, "limit": 7}
                    with patch.object(search, "_simple_index_filters", return_value=False):
                        expected = search.search_page(r, e, query, **kwargs)
                    assert search.search_page(r, e, query, **kwargs) == expected
    nameindex.NAME_CACHE.clear()
