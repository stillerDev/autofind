"""Duplicate report cache retains only the currently answerable generation."""
from __future__ import annotations

import hashlib
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from core import api
from core.store import Store


@pytest.fixture
def isolated_cache(monkeypatch):
    monkeypatch.setenv("AUTOFIND_CURRENT_DUP_CACHE", "1")
    monkeypatch.setattr(api.STATE, "dup_cache", {})
    return api.STATE.dup_cache


def test_new_generation_evicts_old_modes_but_keeps_current_and_other_database(isolated_cache):
    cache = isolated_cache
    old, current = (1, 2), (1, 3)
    db = "synthetic.db"
    store = SimpleNamespace(index_stamp=lambda: current)
    cache[(db, "docs", old)] = [{"old": "docs"}]
    cache[(db, "images", old)] = [{"old": "images"}]
    docs = [{"current": "docs"}]
    other = [{"other": "images"}]
    cache[(db, "docs", current)] = docs
    cache[("other.db", "images", old)] = other
    key = (db, "images", current)
    assert api.Handler._dup_cache_get(store, key) is None
    assert cache == {(db, "docs", current): docs, ("other.db", "images", old): other}
    images = []
    api.Handler._dup_cache_put(store, key, images)
    assert api.Handler._dup_cache_get(store, key) is images
    assert api.Handler._dup_cache_get(store, (db, "docs", current)) is docs
    assert len(cache) == 3


def test_late_scan_cannot_evict_or_overwrite_newer_report(isolated_cache):
    cache = isolated_cache
    old, current = (1, 2), (1, 3)
    db = "synthetic.db"
    store = SimpleNamespace(index_stamp=lambda: current)
    new = [{"new": 1}]
    key = db, "images", current
    cache[key] = new
    old_key = db, "images", old
    assert api.Handler._dup_cache_get(store, old_key) is None
    api.Handler._dup_cache_put(store, old_key, [{"old": 1}])
    assert cache == {key: new}
    with mock.patch.object(store, "index_stamp", side_effect=AssertionError("warm stat")):
        assert api.Handler._dup_cache_get(store, key) is new


def test_real_duplicate_reports_exact_after_writes(tmp_path, monkeypatch, isolated_cache):
    db = tmp_path / "synthetic.db"
    with Store(db, ram_bm25=False) as writer:
        writer.conn.executemany("INSERT INTO dirs(path) VALUES(?)",
                                [("C:/Synthetic/First",), ("C:/Synthetic/Second",)])
        digest = hashlib.sha256(b"synthetic-image").digest()
        writer.conn.executemany(
            "INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            [(1, 1, "same.png", 13, 1, digest, "image", 0),
             (2, 2, "same.png", 13, 2, digest, "image", 0)],
        )
        writer.commit()
        handler = SimpleNamespace(db_path=db)
        with Store(db, readonly=True, ram_bm25=False) as reader:
            expected = reader.duplicate_images()
            assert len(expected) == 1
            old = api.Handler._dup_groups(handler, reader, "images")
            assert old == expected
            old_stamp = reader.index_stamp()
            time.sleep(0.03)  # Ensure an observable filesystem generation on Windows.
            writer.conn.execute("UPDATE file_rows SET mtime=3 WHERE id=1")
            writer.commit()
            writer.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            assert reader.index_stamp() != old_stamp
            fresh = api.Handler._dup_groups(handler, reader, "images")
            assert fresh == reader.duplicate_images()
            assert fresh != old
            assert len(isolated_cache) == 1
            assert api.Handler._dup_groups(handler, reader, "images") is fresh
            # Legacy behavior remains selectable.
            monkeypatch.setenv("AUTOFIND_CURRENT_DUP_CACHE", "0")
            old_stamp = reader.index_stamp()
            time.sleep(0.03)
            writer.conn.execute("UPDATE file_rows SET mtime=4 WHERE id=1")
            writer.commit()
            writer.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            assert reader.index_stamp() != old_stamp
            assert api.Handler._dup_groups(handler, reader, "images") == reader.duplicate_images()
            assert len(isolated_cache) == 2
