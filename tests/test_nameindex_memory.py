"""Fresh NameIndex keeps only one file-backed copy; no plaintext for sealed DBs."""

import gc
import sqlite3
from types import SimpleNamespace
from unittest import mock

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
        ("Invoice-2024.txt", "Invoice-2025.csv", "Привет.txt", "report.md"), 1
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


def check_parity(a, b):
    for name in (
        "ids",
        "masks",
        "sizes",
        "mtimes",
        "name_len",
        "name_chars",
        "offsets",
        "name_offsets",
        "path_offsets",
        "path_lower_offsets",
        "kind_codes",
        "alpha_starts",
        "alpha_positions",
        "blob_array",
        "name_blob_array",
        "path_blob_array",
        "path_lower_array",
    ):
        np.testing.assert_array_equal(getattr(a, name), getattr(b, name))
    for q in ("invoice", "i202", "привет", "report", "missing", "docs invoice"):
        assert a.search(q, 12) == b.search(q, 12)


def test_fresh_mmap_parity_and_reader_lifetime(store, monkeypatch):
    monkeypatch.setattr(n, "MMAP_MIN_FILES", 1)
    ref = n.NameIndex.from_rows(
        store.conn.execute("SELECT id,path,name,char_mask,kind,size,mtime FROM files").fetchall(), 0
    )
    mapped = n.load(store)
    assert isinstance(mapped.blob_array, np.memmap)
    assert not mapped.blob_array.flags.writeable
    check_parity(ref, mapped)
    n.NAME_CACHE.clear()
    # Clearing the cache drops its ownership alone: a concurrent caller still
    # reading the old index retains a safe mapping until it releases the object.
    check_parity(ref, mapped)
    check_parity(ref, n.load(store))


def test_write_failure_keeps_heap(store):
    with mock.patch.object(n.NameIndex, "save_sidecar", side_effect=OSError("read only")):
        index = n._build(store)
    assert not isinstance(index.blob_array, np.memmap)
    assert index.search("invoice", 10)


def test_sealed_never_reopens_plaintext(store):
    store.conn.execute("INSERT INTO meta VALUES ('sealed','1')")
    store.conn.commit()
    with (
        mock.patch.object(n.NameIndex, "save_sidecar") as save,
        mock.patch.object(n, "_load_sidecar") as load,
    ):
        index = n._build(store)
    save.assert_not_called()
    load.assert_not_called()
    assert index.search("invoice", 10)
    assert not list(store.path.parent.glob("*.nameidx*"))


def test_small_corpus_fresh_and_sidecar_do_not_lock_files(store):
    first = n.load(store)
    assert not isinstance(first.blob_array, np.memmap)
    n.NAME_CACHE.clear()
    second = n.load(store)
    assert not isinstance(second.blob_array, np.memmap)
    check_parity(first, second)
    # Windows refuses removal if any live view holds an open mapping.
    for path in store.path.parent.glob("*.nameidx*"):
        path.unlink()
    check_parity(first, second)


def test_cache_clear_releases_large_mapping_for_purge(store, monkeypatch):
    monkeypatch.setattr(n, "MMAP_MIN_FILES", 1)
    assert isinstance(n.load(store).blob_array, np.memmap)
    n.NAME_CACHE.clear()
    gc.collect()
    for path in store.path.parent.glob("*.nameidx*"):
        path.unlink()
