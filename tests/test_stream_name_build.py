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


def test_default_tiled_alpha_matches_legacy_and_stream_across_boundaries(monkeypatch):
    rng = random.Random(2027)
    names = ["".join(rng.choices(" abcDE\u041f\u0440\u0451\u6c49\U0001f600-_123", k=360)) + ".txt"
             for _ in range(6000)]
    names += ["", "\ud800.txt", "A\x00b\u0130.txt", "A-1-2.B"]
    rows = rows_for(names, [i // 3 for i in range(len(names))])
    with monkeypatch.context() as legacy:
        legacy.setattr(nameindex, "ALPHA_TILE_MIN_BYTES", 2**40)
        expected = nameindex.NameIndex.from_rows(rows)
    assert len(expected.blob_array) >= nameindex.ALPHA_TILE_MIN_BYTES
    actual = nameindex.NameIndex.from_rows(rows)
    check_parity(expected, actual)
    check_parity(expected, nameindex.NameIndex.from_row_iter(iter(rows)))


def test_tiled_alpha_all_byte_columns_and_empty(monkeypatch):
    monkeypatch.setattr(nameindex, "ALPHA_TILE_BYTES", 17)
    blob = np.tile(np.arange(256, dtype=np.uint8)[::-1], 13)
    for flat in (blob, blob[::3], blob[:0], blob[0:10]):
        starts, positions = nameindex._tiled_alpha_table(flat)
        expected = [np.flatnonzero(flat == b).astype(np.int32) for b in nameindex.ALPHABET_BYTES]
        offsets = np.concatenate(([0], np.cumsum([len(x) for x in expected])))
        np.testing.assert_array_equal(starts, offsets)
        np.testing.assert_array_equal(positions, np.concatenate(expected))


def test_adaptive_stream_mode_and_explicit_choices(monkeypatch):
    monkeypatch.delenv("AUTOFIND_STREAM_NAME_BUILD", raising=False)
    minimum = nameindex.NAME_AUTO_STREAM_MIN_FILES
    assert not nameindex.streaming_name_build_enabled(None)
    assert not nameindex.streaming_name_build_enabled(minimum - 1)
    assert nameindex.streaming_name_build_enabled(minimum)
    monkeypatch.setenv("AUTOFIND_STREAM_NAME_BUILD", "0")
    assert not nameindex.streaming_name_build_enabled(minimum * 2)
    monkeypatch.setenv("AUTOFIND_STREAM_NAME_BUILD", "1")
    assert nameindex.streaming_name_build_enabled(None)
    monkeypatch.setenv("AUTOFIND_STREAM_NAME_BUILD", "auto")
    assert nameindex.streaming_name_build_enabled(minimum)


def test_automatic_positional_stream_preserves_store_and_sidecar(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOFIND_STREAM_NAME_BUILD", raising=False)
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")
    monkeypatch.setattr(nameindex, "NAME_AUTO_STREAM_MIN_FILES", 3)
    monkeypatch.setattr(nameindex, "MMAP_MIN_FILES", 1)
    db = tmp_path / "index.db"
    with Store(db, ram_bm25=False) as store:
        for i, name in enumerate(("Report A.txt", "\u041e\u0442\u0447\u0435\u0442.txt", "\u6c49\u5b57.txt", "file\u0130.txt")):
            store.upsert_file(str(tmp_path / name), 100 + i, i + 1, str(i), "text")
        store.commit()
        original_factory = store.conn.row_factory
        rows = store.conn.execute("SELECT id,path,name,char_mask,kind,size,mtime FROM files").fetchall()
        expected = nameindex.NameIndex.from_rows(rows)
        with patch.object(nameindex.NameIndex, "from_row_iter", wraps=nameindex.NameIndex.from_row_iter) as build:
            actual = nameindex._build(store)
            assert build.call_args.kwargs["positional"] is True
        assert isinstance(actual.blob_array, np.memmap)
        assert store.conn.row_factory is original_factory
        assert store.conn.execute("SELECT id FROM files LIMIT 1").fetchone()["id"] > 0
        check_parity(expected, actual)
        check_parity(expected, nameindex.NameIndex.from_row_iter(iter(map(tuple,rows)), positional=True))
        del actual
        nameindex.NAME_CACHE.clear()
        monkeypatch.setenv("AUTOFIND_STREAM_NAME_BUILD", "0")
        with patch.object(nameindex.NameIndex, "from_rows", side_effect=AssertionError("unexpected rebuild")):
            actual = nameindex._build(store)
        check_parity(expected, actual)
        del actual
        nameindex.NAME_CACHE.clear()
