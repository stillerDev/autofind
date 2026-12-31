"""Streaming packed file vectors retain immutable snapshot/cache semantics."""

import sqlite3

import numpy as np

from core import filevec
from core import store_file_vectors as vectors


def test_streamed_loader_exact_and_generation_rechecked(tmp_path, monkeypatch):
    conn=sqlite3.connect(tmp_path/"vectors.db")
    conn.row_factory=sqlite3.Row
    conn.execute("CREATE TABLE file_vectors(file_id INTEGER PRIMARY KEY, dim INTEGER, bits BLOB)")
    rng=np.random.default_rng(2027)
    conn.executemany("INSERT INTO file_vectors VALUES (?,384,?)",
                     [(i+20, rng.bytes(48)) for i in range(500)])
    conn.execute("INSERT INTO file_vectors VALUES(1,8,?)",(b'\x01',))
    conn.commit()
    try:
        vectors.clear()
        monkeypatch.setenv("AUTOFIND_STREAM_FILE_VECTORS","0")
        old_ids,old_bits,_=vectors.load_file_vectors(conn,("base",),384)
        vectors.clear()
        monkeypatch.setenv("AUTOFIND_STREAM_FILE_VECTORS","1")
        key=("expected",)
        ids,bits,published=vectors.load_file_vectors(conn,key,384,verify=lambda:("changed",))
        assert not published and vectors.CACHE["key"] is None
        np.testing.assert_array_equal(ids,old_ids)
        np.testing.assert_array_equal(bits,old_bits)
        q=rng.standard_normal(384,dtype=np.float32)
        np.testing.assert_array_equal(filevec.lut_scores(bits,q),filevec.lut_scores(old_bits,q))
        assert not ids.flags.writeable and not bits.flags.writeable
        ids,bits,published=vectors.load_file_vectors(conn,key,384,verify=lambda:key)
        assert published
        again_ids,again_bits,published=vectors.load_file_vectors(conn,key,384)
        assert again_ids is ids and again_bits is bits and not published
        assert conn.row_factory is sqlite3.Row
        vectors.clear()
        empty_ids,empty_bits,_=vectors.load_file_vectors(conn,("empty",),537)
        assert empty_ids.shape==(0,) and empty_bits.shape==(0,0)
    finally:
        vectors.clear()
        conn.close()
