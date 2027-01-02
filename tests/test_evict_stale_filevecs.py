"""A cache replacement can drop old ownership, never a live read snapshot."""
from __future__ import annotations

import sqlite3
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import numpy as np
import pytest

from core import store_file_vectors as vf
from core.embed import HashingEmbedder
from core.store import Store, VectorCache


@pytest.mark.parametrize("before,after,want", [
    (("filevec-revision", "a", (1, 2), 384, 3, "epoch", 10), ("filevec-revision", "a", (1, 2), 384, 3, "epoch", 11), True),
    (("filevec-revision", "a", (1, 2), 384, 3, "epoch", 10), ("filevec-revision", "a", (1, 3), 384, 3, "epoch", 11), False),
    (("filevec-revision", "a", (1, 2), 384, 3, "epoch", 10), ("filevec-revision", "a", (1, 2), 384, 3, "other", 11), False),
    (("filevec-revision", "a", (1, 2), 384, 3, "epoch", 10), ("filevec-revision", "a", (1, 2), 384, 3, "epoch", 9), False),
    (("filevec-reader", (1, 2), "reader", 384, 3, 0), ("filevec-reader", (1, 2), "reader", 384, 4, 0), True),
    (("filevec-reader", (1, 2), "reader", 384, 3, 0), ("filevec-reader", (1, 2), "other", 384, 4, 0), False),
    (("filevec-reader", (1, 2), "reader", 384, 3, 2), ("filevec-reader", (1, 2), "reader", 384, 4, 0), False),
    (("filevec-clock", 384, ("afgen1", "db", 3, "epoch", False, "vectors", 1)), ("filevec-clock", 384, ("afgen1", "db", 3, "epoch", False, "vectors", 2)), True),
    (("filevec-clock", 384, ("afgen1", "db", 3, "epoch", False, "vectors", 1)), ("filevec-clock", 384, ("afgen1", "db", 3, "epoch", True, "vectors", 2)), False),
    (("filevec-clock", 384, ("afgen1", "db", 3, "epoch", False, "vectors", 1)), ("filevec-clock", 768, ("afgen1", "db", 3, "epoch", False, "vectors", 2)), False),
    (("test",), ("other",), False),
])
def test_scope_and_monotonicity(before, after, want):
    assert vf._supersedes_vector_key(before, after) is want


@pytest.mark.parametrize("profile", ["legacy", "revision", "clock"])
def test_real_store_refresh_releases_cache_ownership_not_live_reference(tmp_path, monkeypatch, profile):
    monkeypatch.setenv("AUTOFIND_VECTOR_REVISION", str(int(profile == "revision")))
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", str(int(profile == "clock")))
    monkeypatch.setenv("AUTOFIND_EVICT_STALE_FILEVECS", "1")
    monkeypatch.setattr(vf, "_STALE_EVICT_MIN_BYTES", 0)
    db = tmp_path / "index.db"
    e = HashingEmbedder()
    vf.clear()
    try:
        with Store(db, e.name, e.dim) as writer:
            fid = writer.upsert_file(str(tmp_path / "public.txt"), 128, 1, b"hash", "text")
            writer.conn.execute("INSERT INTO file_vectors VALUES (?,384,?)", (fid, b"\x00" * 48))
            writer.commit()
        with Store(db, e.name, e.dim, readonly=True, cache=VectorCache()) as reader, closing(sqlite3.connect(db)) as external:
            q = np.ones(384, dtype=np.float32)
            ids, live = reader.packed_index()
            original_key = vf.CACHE["key"]
            assert original_key[0] == {"legacy": "filevec-reader", "revision": "filevec-revision", "clock": "filevec-clock"}[profile]
            first = reader.knn(q, 1)
            assert first[0][1] < 0
            # Rollback must not retire a still-current cache entry.
            external.execute("UPDATE file_vectors SET bits=? WHERE file_id=?", (b"\xff" * 48, fid))
            external.rollback()
            assert reader.packed_index()[1] is live
            external.execute("UPDATE file_vectors SET bits=? WHERE file_id=?", (b"\xff" * 48, fid))
            external.commit()
            states = []
            reader.conn.set_trace_callback(lambda sql: states.append(vf.CACHE["key"]) if "SELECT file_id, bits FROM file_vectors" in sql else None)
            # Hold the old immutable array across a real cache refresh in a
            # separate consumer thread. No cache invalidation/unmapping may
            # revoke that reference before the consumer returns.
            release = threading.Event()
            with ThreadPoolExecutor(max_workers=1) as pool:
                def consumer(snapshot):
                    if not release.wait(5):
                        raise TimeoutError("test query did not finish")
                    return snapshot.tobytes()

                pending = pool.submit(consumer, live)
                try:
                    second = reader.knn(q, 1)
                finally:
                    release.set()
                assert pending.result() == b"\x00" * 48
            reader.conn.set_trace_callback(None)
            assert states == [None]
            assert second[0][1] > 0 and second[0][0] == ids[0]
            assert not live.flags.writeable and live.tobytes() == b"\x00" * 48
            # Without another caller's reference, old cache memory is collectible.
            current = reader.packed_index()[1]
            weak = weakref.ref(current)
            del current
            external.execute("UPDATE file_vectors SET bits=? WHERE file_id=?", (b"\x00" * 48, fid))
            external.commit()
            assert reader.knn(q, 1) == first
            assert weak() is None
    finally:
        vf.clear()


def test_unverified_load_does_not_publish_or_evict_other_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_EVICT_STALE_FILEVECS", "1")
    monkeypatch.setattr(vf, "_STALE_EVICT_MIN_BYTES", 0)
    vf.clear()
    try:
        with closing(sqlite3.connect(tmp_path / "synthetic.db")) as conn:
            conn.execute("CREATE TABLE file_vectors(file_id INTEGER PRIMARY KEY, dim INTEGER, bits BLOB)")
            conn.execute("INSERT INTO file_vectors VALUES (1,8,x'00')")
            conn.commit()
            old = ("filevec-reader", "db", "reader", 8, 1, 0)
            _, bits, _ = vf.load_file_vectors(conn, old, 8)
            # Different/protected cache keys must not evict an unrelated snapshot.
            for key in (None, ("filevec-reader", "db", "other", 8, 2, 0)):
                _, _, loaded = vf.load_file_vectors(conn, key, 8, verify=lambda: None)
                assert not loaded and vf.CACHE["bits"] is bits
            new = ("filevec-reader", "db", "reader", 8, 2, 0)
            # Direct loader clients without a verification callback retain the
            # old reference until successful replacement, even for known keys.
            states = []
            conn.set_trace_callback(lambda sql: states.append(vf.CACHE["key"]))
            vf.load_file_vectors(conn, new, 8)
            conn.set_trace_callback(None)
            assert states == [old]
            # Reinstall old only for the explicit failed-verification control.
            vf.load_file_vectors(conn, old, 8)
            _, _, loaded = vf.load_file_vectors(conn, new, 8, verify=lambda: None)
            assert not loaded and vf.CACHE["key"] is None
    finally:
        vf.clear()
