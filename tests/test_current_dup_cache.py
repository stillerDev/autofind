"""Duplicate report cache retains only the currently answerable generation."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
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
            writer.conn.execute("UPDATE file_rows SET mtime=4 WHERE id=1")
            writer.commit()
            writer.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            assert reader.index_stamp() != old_stamp
            assert api.Handler._dup_groups(handler, reader, "images") == reader.duplicate_images()
            assert len(isolated_cache) == 2


@pytest.mark.parametrize("clock", ["0","1"])
def test_same_mtime_commit_does_not_reuse_duplicate_report(tmp_path, monkeypatch, isolated_cache, clock):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK",clock)
    monkeypatch.setenv("AUTOFIND_CURRENT_DUP_CACHE","0")
    db=tmp_path/"fixture.db"
    with Store(db,ram_bm25=False) as writer:
        writer.conn.executemany("INSERT INTO dirs(path) VALUES(?)",[("C:/A",),("C:/B",)])
        digest=hashlib.sha256(b"synthetic-image").digest()
        writer.conn.executemany(
            "INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at) VALUES(?,?,?,?,?,?,?,?)",
            [(1,1,"same.png",13,1,digest,"image",0),(2,2,"same.png",13,2,digest,"image",0)],
        )
        writer.commit()
        handler=SimpleNamespace(db_path=db)
        with Store(db,readonly=True,ram_bm25=False) as reader:
            before=api.Handler._dup_groups(handler,reader,"images")
            assert before[0]["items"][0]["mtime"]==1
            paths=[db,Path(str(db)+"-wal")]
            stamps=[path.stat() for path in paths]
            writer.conn.execute("UPDATE file_rows SET mtime=3 WHERE id=1")
            writer.commit()
            for path,stat in zip(paths,stamps):
                os.utime(path,ns=(stat.st_atime_ns,stat.st_mtime_ns))
                assert path.stat().st_mtime_ns==stat.st_mtime_ns
            fresh=api.Handler._dup_groups(handler,reader,"images")
            assert fresh==reader.duplicate_images()
            assert fresh!=before
            with Store(db,readonly=True,ram_bm25=False) as other:
                assert api.Handler._dup_groups(handler,other,"images")==fresh


def test_unproven_generation_is_not_cached(monkeypatch, isolated_cache):
    monkeypatch.setenv("AUTOFIND_CURRENT_DUP_CACHE","0")
    store=SimpleNamespace(index_stamp=lambda:None)
    key=("fixture","docs",None)
    api.Handler._dup_cache_put(store,key,[{"unverified":1}])
    assert api.Handler._dup_cache_get(store,key) is None
    assert not isolated_cache


def test_late_report_is_not_published_even_with_legacy_eviction(monkeypatch, isolated_cache):
    monkeypatch.setenv("AUTOFIND_CURRENT_DUP_CACHE","0")
    store=SimpleNamespace(index_stamp=lambda:(2,3))
    api.Handler._dup_cache_put(store,("fixture","docs",(1,2)),[{"old":1}])
    assert not isolated_cache


def test_duplicate_endpoints_reuse_leased_reader_without_extra_permanent_handle(tmp_path, monkeypatch, isolated_cache):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK","0")
    db=tmp_path/"fixture.db"
    pool=api._ReadStores(limit=1)
    monkeypatch.setattr(api.STATE,"read_stores",pool)
    opened=[]
    replies=[]
    events=[]
    with Store(db,ram_bm25=False):
        pass
    def open_store():
        store=Store(db,readonly=True,ram_bm25=False)
        opened.append(store)
        return store
    handler=SimpleNamespace(db_path=db,_store=open_store,_json=replies.append,
                            send_response=lambda *_:None, send_header=lambda *_:None,
                            end_headers=lambda:None,_dup_event=events.append,_dup_progress=lambda *_:None)
    handler._dup_groups=lambda store,mode:api.Handler._dup_groups(handler,store,mode)
    try:
        api.Handler._duplicates(handler,{"mode":["images"]})
        api.Handler._duplicates(handler,{"mode":["images"]})
        api.Handler._duplicates_stream(handler,{"mode":["docs"]})
        api.Handler._duplicates_stream(handler,{"mode":["docs"]})
        assert len(opened)==1
        assert replies[0]["groups"] is replies[1]["groups"]
        assert [event for event in events if event["type"]=="done"]==[
            {"type":"done","mode":"docs","groups":[]},
            {"type":"done","mode":"docs","groups":[]},
        ]
        assert pool._in_use==0
    finally:
        pool.shutdown()
