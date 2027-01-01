"""Best-sort listing must accept the unaligned packed NameIndex sidecar."""
import gc
from dataclasses import asdict
from unittest.mock import patch

import numpy as np
import pytest

from core import nameindex, search
from core.embed import HashingEmbedder
from core.store import Store


@pytest.mark.parametrize("mapped", [False, True])
def test_best_filter_listing_after_packed_sidecar_reload(tmp_path, monkeypatch, mapped):
    db = tmp_path / "index.db"
    embedder = HashingEmbedder()
    # These three path lengths place the packed numeric offsets on an
    # unaligned boundary after the four variable-length text blobs.
    with Store(db, embedder.name, embedder.dim, ram_bm25=False) as store:
        for i, path in enumerate([r"C:\fixture\b.txt", r"C:\fixture\A.txt", r"C:\fixture\a.txt"]):
            file_id = store.upsert_file(path, 20 + i, 1.0 + i, f"x{i}", "text")
            store.replace_chunks(file_id, ["fixture words"], None)

    monkeypatch.setattr(nameindex, "MMAP_MIN_FILES", 1 if mapped else 100000)
    try:
        with Store(db, embedder.name, embedder.dim, readonly=True, ram_bm25=False) as store:
            nameindex.NAME_CACHE.clear()
            nameindex.load(store)  # persist the real packed sidecar
            nameindex.NAME_CACHE.clear()
            index = nameindex.load(store)
            assert isinstance(index.path_blob_array, np.memmap) is mapped
            assert not index.path_offsets.flags.aligned
            view = memoryview(index.path_offsets).cast("B").cast("q")
            assert view.obj is index.path_offsets  # both casts preserve the original allocation
            assert list(view) == index.path_offsets.tolist()
            del view
            listing = search._listing

            def reference(store, parsed, sort, since=None, keep=None, skip=None):
                return listing(store, parsed, sort, since, keep=None)

            for query in ("type:text", "-content:missingzz"):
                for offset, limit in ((0, 1), (0, 3), (1, 1), (2, 2)):
                    kwargs = {"sort": "best", "offset": offset, "limit": limit,
                              "group": False, "load_usage": True}
                    with patch.object(search, "_listing", reference):
                        expected = search.search_page(store, embedder, query, **kwargs)
                    actual = search.search_page(store, embedder, query, **kwargs)
                    assert asdict(actual) == asdict(expected)
            del index
    finally:
        nameindex.NAME_CACHE.clear()
        gc.collect()
