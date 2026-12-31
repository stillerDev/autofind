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
    w.commit()
    w.close()
    r = Store(p, e.name, e.dim, readonly=True)
    try:
        queries = [
            "name:invoice",
            "-name:invoice",
            "name:invoice ext:txt",
            "name:invoice -name:final",
            "name:report",
            "name:missing",
            "name:\u03bf\u03c2",
            "name:i\u0307st",
            "-name:invoice -content:x",
        ]
        for q in queries:
            for sort in ["name", "newest"]:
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
            page = search.search_page(r, e, "-name:z", group=False)
            assert len(page.hits) == 1
    finally:
        r.close()
        w.close()
