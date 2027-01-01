"""Bound the broad fallback's numeric Python scalar lists without changing order."""
from array import array
from types import SimpleNamespace

import numpy as np

from core import search
from core.embed import HashingEmbedder
from core.query import ParsedQuery
from core.store import Store


def test_numeric_tiles_preserve_order_types_and_nonfinite_bits(monkeypatch):
    monkeypatch.setattr(search, "_LISTING_NUMERIC_TILE", 3)
    index = SimpleNamespace(
        sizes=np.array([0, 1, 2**62, 3, 5, 6, 9], dtype=np.int64),
        ids=np.array([-5, 8, 2**62, 1, 0, 99, 22], dtype=np.int64),
        mtimes=np.array([0.0, -0.0, np.nan, np.inf, -np.inf, 9.0, 1.0], dtype=np.float64),
    )
    for positions in (range(7), range(6, -1, -2), array("q", [6, 0, 1, 3, 2, 5, 4]),
                      np.arange(7)[::-1], [1, 1, 0, 6, 2], []):
        actual = list(search._listing_numeric_rows(index, positions))
        assert len(actual) == len(positions)
        for (i, size, mtime, fid), pos in zip(actual, positions):
            assert i == pos and type(size) is int and type(fid) is int and type(mtime) is float
            assert size == index.sizes[pos] and fid == index.ids[pos]
            assert np.float64(mtime).tobytes() == index.mtimes[pos].tobytes()


def test_broad_listing_tiled_exact_all_sort_orders(tmp_path, monkeypatch):
    embedder = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, embedder.name, embedder.dim, ram_bm25=False) as store:
        for i in range(50):
            fid = store.upsert_file(str(tmp_path / f"report-{i:02d}-\u00e9.txt"), i % 7,
                                    i % 9, f"hash{i}", "text")
            if i % 5 == 0:
                store.record_open(fid)
        store.commit()
    with Store(db, embedder.name, embedder.dim, readonly=True, ram_bm25=False) as store:
        parsed = ParsedQuery(masks=["*report-0*"])
        for ram in ("0", "1"):
            monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", ram)
            for sort in ("name", "newest", "oldest", "largest", "best"):
                monkeypatch.setattr(search, "_LISTING_NUMERIC_MIN_ROWS", 65_536)
                expected = search._listing(store, parsed, sort)
                monkeypatch.setattr(search, "_LISTING_NUMERIC_MIN_ROWS", 1)
                monkeypatch.setattr(search, "_LISTING_NUMERIC_TILE", 7)
                assert search._listing(store, parsed, sort) == expected
