"""Opt-in cached memoryview slicing matches the NumPy blob accessors exactly."""

import gc
import sqlite3
from types import SimpleNamespace

import numpy as np
import pytest

from core import nameindex as n


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "index.db"
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute(
        "CREATE TABLE files (id INTEGER, path TEXT, name TEXT, char_mask INTEGER, kind TEXT, size INTEGER, mtime REAL, indexed_at REAL)"
    )
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    for i, name in enumerate(
        ("Invoice-2024.txt", "Invoice-2025.csv", "Привет.txt", "报告 2026.md"), 1
    ):
        mask = n.char_mask(name.lower())
        mask = mask - (1 << 64) if mask >= 1 << 63 else mask
        con.execute(
            "INSERT INTO files VALUES (?,?,?,?,?,?,?,?)",
            (i, "C:/docs/" + name, name, mask, "doc", 100, i, i),
        )
    con.commit()
    yield SimpleNamespace(path=path, conn=con)
    n.NAME_CACHE.clear()
    gc.collect()
    con.close()


def _accessors(index):
    return (
        [index.name(i) for i in range(len(index))],
        [index.lower(i) for i in range(len(index))],
        [index.path(i) for i in range(len(index))],
        [index.kind(i) for i in range(len(index))],
    )


def test_fast_slice_matches_legacy_on_fresh_and_mapped_index(store, monkeypatch):
    monkeypatch.setattr(n, "MMAP_MIN_FILES", 1)
    rows = store.conn.execute(
        "SELECT id,path,name,char_mask,kind,size,mtime FROM files"
    ).fetchall()
    monkeypatch.setenv("AUTOFIND_FAST_NAME_SLICE", "0")
    legacy = n.NameIndex.from_rows(rows, 0)
    legacy_mapped = n.load(store)
    monkeypatch.setenv("AUTOFIND_FAST_NAME_SLICE", "1")
    fast = n.NameIndex.from_rows(rows, 0)
    fast_mapped = n.load(store)
    assert isinstance(fast_mapped.path_blob, np.memmap)
    expected = _accessors(legacy)
    assert _accessors(legacy_mapped) == expected
    assert _accessors(fast) == expected
    assert _accessors(fast_mapped) == expected
    for query in ("invoice", "i202", "привет", "报告", "missing", "docs invoice"):
        assert fast_mapped.search(query, 12) == legacy_mapped.search(query, 12)
    # The mapped variant keeps one cached memoryview per blob, not per record.
    assert len(fast_mapped._blob_views) <= 4
    assert all(view.obj is buf for buf, view in fast_mapped._blob_views.values())


def test_fast_slice_falls_back_for_non_byte_views(monkeypatch):
    monkeypatch.setenv("AUTOFIND_FAST_NAME_SLICE", "1")
    index = n.NameIndex(
        np.array([1], dtype=np.int64),
        np.array([1], dtype=np.int64),
        ["alpha.txt"],
        ["alpha.txt"],
        ["C:/docs/alpha.txt"],
        ["text"],
        np.array([10], dtype=np.int64),
        np.array([1.0], dtype=np.float64),
    )
    assert index._slice(np.array([65, 66, 0], dtype=np.uint16), 0, 2) == b"A\x00B"
    assert index._slice(np.array([65, 66, 0], dtype=np.uint8)[::2], 0, 2) == b"A"
