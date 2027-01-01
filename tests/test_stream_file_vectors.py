"""Streaming packed file vectors retain immutable snapshot/cache semantics."""

import sqlite3
from io import BytesIO

import numpy as np
import pytest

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

@pytest.mark.parametrize("count", [0, 16382, 16383, 16384])
def test_auto_loader_threshold_and_explicit_modes(count, monkeypatch):
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE file_vectors(file_id INTEGER PRIMARY KEY, dim INTEGER, bits BLOB)")
        rows = [(-10 + i * 5, 16, bytes((i % 256, (i + 17) % 256))) for i in range(count)]
        conn.executemany("INSERT INTO file_vectors VALUES (?, ?, ?)", reversed(rows))
        conn.execute("INSERT INTO file_vectors VALUES (?, ?, ?)", (2**62, 16, b"\x10\x20"))
        conn.execute("INSERT INTO file_vectors VALUES (?, ?, ?)", (-2**62, 8, b"\x00"))
        count += 1
        conn.commit()
        monkeypatch.setenv("AUTOFIND_STREAM_FILE_VECTORS", "0")
        ids, bits, _ = vectors.load_file_vectors(conn, None, 16)
        called = []

        def tracked_buffer():
            called.append(True)
            return BytesIO()

        monkeypatch.setattr(vectors, "BytesIO", tracked_buffer)
        for mode, streamed in ((None, count >= vectors._STREAM_AUTO_ROWS),
                               ("auto", count >= vectors._STREAM_AUTO_ROWS),
                               ("0", False), ("1", True)):
            called.clear()
            if mode is None:
                monkeypatch.delenv("AUTOFIND_STREAM_FILE_VECTORS", raising=False)
            else:
                monkeypatch.setenv("AUTOFIND_STREAM_FILE_VECTORS", mode)
            result_ids, result_bits, published = vectors.load_file_vectors(
                conn, ("test",), 16, verify=lambda: ("changed",),
            )
            assert not published
            assert bool(called) == streamed
            np.testing.assert_array_equal(result_ids, ids)
            np.testing.assert_array_equal(result_bits, bits)
            assert not result_ids.flags.writeable
            assert not result_bits.flags.writeable
            with pytest.raises(ValueError):
                result_bits.setflags(write=True)
            assert conn.row_factory is sqlite3.Row
        monkeypatch.delenv("AUTOFIND_STREAM_FILE_VECTORS", raising=False)
        empty_ids, empty_bits, _ = vectors.load_file_vectors(conn, None, 777)
        assert empty_ids.shape == (0,) and empty_bits.shape == (0, 0)
    conn.close()
