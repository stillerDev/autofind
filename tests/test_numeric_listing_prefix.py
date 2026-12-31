"""Numeric filter listings preserve the complete legacy order and visible metadata."""

from dataclasses import asdict
from unittest.mock import patch

import numpy as np
import pytest

from core import search
from core.embed import HashingEmbedder
from core.store import Store


def test_numeric_prefix_integer_precision_and_cutoff_ties():
    class Index:
        sizes = np.array([2**63 - 1, 2**63 - 2, 2**63 - 1, -2**63, 1], dtype=np.int64)
        mtimes = np.array([3, 5, 3, 0, 3], dtype=np.float64)
        paths = ["z", "b", "a", "m", "c"]

        def path(self, pos):
            return self.paths[pos]

    idx = Index()
    pos = np.array([0, 1, 2, 3, 4], dtype=np.intp)
    for count in range(7):
        assert search._listing_numeric_prefix(idx, pos, "largest", count) == sorted(
            pos.tolist(), key=lambda i: (-int(idx.sizes[i]), idx.path(i))
        )[:count]
        assert search._listing_numeric_prefix(idx, pos, "oldest", count) == sorted(
            pos.tolist(), key=lambda i: (float(idx.mtimes[i]), idx.path(i))
        )[:count]
    idx.mtimes[0] = float("nan")
    assert search._listing_numeric_prefix(idx, pos, "oldest", 2) is None


@pytest.mark.parametrize("sort", ["largest", "oldest"])
def test_numeric_listing_legacy_page_parity(tmp_path, sort):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        for i in range(1100):
            kind = "text" if i % 5 else "code"
            # Lots of identical sort keys, deliberate group collisions, mixed
            # path cases and non-ASCII names. Larger offsets cross group window.
            name = (
                f"report_v{i:04}.txt" if i < 520
                else f"\u041E\u0442\u0447\u0435\u0442_{i:04}.{'py' if kind == 'code' else 'txt'}"
            )
            fid = w.upsert_file(str(tmp_path / ("A" if i % 2 else "b") / name),
                                50 + i % 4, 1700000000 + i % 6, f"h{i}", kind)
            if i % 31 == 0:
                w.replace_chunks(fid, "word needle")
        w.commit()
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
        listing = search._listing

        def reference(store, parsed, sort, since=None, keep=None, skip=None):
            return listing(store, parsed, sort, since, keep=None)

        for q in ("", "type:text", "size:>50b type:text", "-name:report",
                  f'in:"{tmp_path / "A"}" ext:txt', "-content:needle", "type:image"):
            for group, offset, limit in ((False, 0, 13), (True, 0, 17), (True, 95, 29),
                                         (True, 550, 20), (True, 1100, 50)):
                kwargs = {"sort": sort, "group": group, "offset": offset, "limit": limit}
                with patch.object(search, "_listing", reference):
                    expected = search.search_page(r, e, q, **kwargs)
                actual = search.search_page(r, e, q, **kwargs)
                assert asdict(actual) == asdict(expected), (q, sort, group, offset)
