"""Streaming cold NameIndex builds preserve the existing cache format."""

import random
from unittest.mock import patch

import numpy as np

from core import nameindex
from core.embed import HashingEmbedder
from core.store import Store
from tests.test_bounded_name_memory import rows_for
from tests.test_nameindex_memory import check_parity


def test_streamed_arrays_and_chunk_boundaries():
    rng = random.Random(2027)
    names = ["".join(rng.choices(" abcDEфЖ文件-_123", k=rng.randrange(150, 450)))
             for _ in range(2200)]
    rows = rows_for(names, [i // 3 for i in range(len(names))])
    expected = nameindex.NameIndex.from_rows(rows)
    assert len(expected.blob_array) > 512 * 1024
    actual = nameindex.NameIndex.from_row_iter(iter(rows))
    check_parity(expected, actual)
    assert actual.kind_vocab == expected.kind_vocab
    assert list(actual.name_order) == list(expected.name_order)
    assert list(actual.newest_order) == list(expected.newest_order)
    for q in ["abc", "ed", "ab1", "文件", "фж", "-1", "missing"]:
        assert actual.search(q, 45) == expected.search(q, 45)


def test_empty_stream():
    check_parity(nameindex.NameIndex.from_rows([]), nameindex.NameIndex.from_row_iter(iter([])))


def test_streamed_sidecar_cross_compatibility_and_seal(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_STREAM_NAME_BUILD", "1")
    monkeypatch.setattr(nameindex, "MMAP_MIN_FILES", 1)
    e = HashingEmbedder()
    try:
        with Store(tmp_path / "index.db", e.name, e.dim, ram_bm25=False) as store:
            for i in range(20):
                store.upsert_file(str(tmp_path / f"Индекс{i}.txt"), 100+i,
                                  i, str(i), "text")
            store.commit()
            rows = store.conn.execute("SELECT id,path,name,char_mask,kind,size,mtime FROM files").fetchall()
            expected = nameindex.NameIndex.from_rows(rows)
            actual = nameindex.load(store)
            assert isinstance(actual.blob_array, np.memmap)
            check_parity(expected, actual)
            del actual
            nameindex.NAME_CACHE.clear()
            monkeypatch.setenv("AUTOFIND_STREAM_NAME_BUILD", "0")
            with patch.object(nameindex.NameIndex, "from_rows", side_effect=AssertionError("unexpected rebuild")):
                actual = nameindex.load(store)
            check_parity(expected, actual)
            del actual
            nameindex.NAME_CACHE.clear()
            # Sealed/no-persistence path uses the same stream but never calls
            # the plaintext sidecar writer.
            monkeypatch.setenv("AUTOFIND_STREAM_NAME_BUILD", "1")
            with (
                patch.object(nameindex, "_can_persist_sidecar", return_value=False),
                patch.object(nameindex.NameIndex, "save_sidecar", side_effect=AssertionError("plaintext sidecar")),
            ):
                check_parity(expected, nameindex._build(store))
            assert not list(tmp_path.glob("*.nameidx*"))
    finally:
        nameindex.NAME_CACHE.clear()
