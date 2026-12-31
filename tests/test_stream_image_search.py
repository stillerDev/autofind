"""Streaming image blob KNN uses the same IDs, scores and top-k tie order."""

import sqlite3

import numpy as np
import pytest

from core import store_image_vectors, vectors


@pytest.mark.parametrize("dim", [2,8,100,384,512])
def test_streamed_image_exact_scores_including_tail_and_ties(tmp_path, monkeypatch, dim):
    db = tmp_path / "vectors.db"
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE vectors(owner_id INTEGER, owner_type TEXT, dim INTEGER, vec BLOB)")
    rng = np.random.default_rng(dim)
    # Cases that exposed a rejected tiled-matvec prototype: ensure exact full-matrix tie parity.
    tile = max(1,min(2048,1024*1024//(dim*4)))
    count = 2*tile+1
    matrix = rng.standard_normal((count,dim),dtype=np.float32)
    matrix[-10:] = matrix[0]
    try:
        conn.executemany("INSERT INTO vectors VALUES (?, 'image', ?, ?)",
                         [(i*2+9,dim,row.tobytes() if i%2 else vectors.quantize_vector(row))
                          for i,row in enumerate(matrix)])
        conn.execute("INSERT INTO vectors VALUES (1,'chunk',?,?)",(dim,matrix[0].tobytes()))
        conn.execute("INSERT INTO vectors VALUES (2,'image',?,?)",(dim+1,b"\0"*((dim+1)*4)))
        conn.commit()
        for query in (matrix[0], matrix[30], np.zeros(dim,dtype=np.float32), rng.standard_normal(dim)):
            monkeypatch.setenv("AUTOFIND_STREAM_IMAGE_SEARCH","0")
            expected=store_image_vectors.search_blob_vectors(conn,query,30)
            monkeypatch.setenv("AUTOFIND_STREAM_IMAGE_SEARCH","1")
            assert store_image_vectors.search_blob_vectors(conn,query,30)==expected
        assert store_image_vectors.search_blob_vectors(conn,np.ones(dim,np.float32),0)==[]
    finally:
        conn.close()


def test_empty_and_malformed_width_fallback(tmp_path, monkeypatch):
    conn=sqlite3.connect(tmp_path/"vectors.db")
    conn.row_factory=sqlite3.Row
    conn.execute("CREATE TABLE vectors(owner_id INTEGER, owner_type TEXT, dim INTEGER, vec BLOB)")
    monkeypatch.setenv("AUTOFIND_STREAM_IMAGE_SEARCH","1")
    q=np.ones(8,np.float32)
    try:
        assert store_image_vectors.search_blob_vectors(conn,q,30)==[]
        conn.execute("INSERT INTO vectors VALUES(1,'image',8,?)",(b"\0"*11,))
        # One malformed row of wrong width returns no result in the legacy
        # loader; the bounded path must not reinterpret it.
        assert store_image_vectors.search_blob_vectors(conn,q,30)==[]
        conn.execute("INSERT INTO vectors VALUES(2,'image',8,?)",(q.tobytes(),))
        # Mixed widths are rejected by the existing vstack loader.
        with pytest.raises(ValueError):
            store_image_vectors.search_blob_vectors(conn,q,30)
    finally:
        conn.close()

@pytest.mark.parametrize("hint",[0,1,100])
def test_count_hint_can_be_stale(tmp_path, monkeypatch, hint):
    conn=sqlite3.connect(tmp_path/"vectors.db")
    conn.row_factory=sqlite3.Row
    conn.execute("CREATE TABLE vectors(owner_id INTEGER, owner_type TEXT, dim INTEGER, vec BLOB)")
    q=np.arange(8,dtype=np.float32)
    conn.executemany("INSERT INTO vectors VALUES (?, 'image', 8, ?)",
                     [(index+1,(q+index).tobytes()) for index in range(3)])

    class HintCursor:
        def fetchone(self):
            return (hint,)

    class HintConnection:
        def execute(self, sql, params=()):
            return HintCursor() if sql.startswith("SELECT COUNT(*)") else conn.execute(sql,params)
    try:
        monkeypatch.setenv("AUTOFIND_STREAM_IMAGE_SEARCH","0")
        expected_ids, expected_matrix=store_image_vectors.image_index(conn)
        monkeypatch.setenv("AUTOFIND_STREAM_IMAGE_SEARCH","1")
        actual_ids, actual_matrix=store_image_vectors.image_index(HintConnection())
        np.testing.assert_array_equal(actual_ids,expected_ids)
        np.testing.assert_array_equal(actual_matrix,expected_matrix)
        assert actual_matrix.flags.c_contiguous
    finally:
        conn.close()
