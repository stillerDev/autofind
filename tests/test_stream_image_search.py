"""Streaming image blob KNN uses the same IDs, scores and top-k tie order."""

import sqlite3
import struct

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

@pytest.mark.parametrize("dim", [2, 8, 384, 512])
def test_batched_image_decode_matches_scalar_bytes(tmp_path, monkeypatch, dim):
    conn = sqlite3.connect(tmp_path / "vectors.db")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE vectors(owner_id INTEGER, owner_type TEXT, dim INTEGER, vec BLOB)")
    rng = np.random.default_rng(dim)
    raw = rng.standard_normal((1301, dim), dtype=np.float32)
    raw[-1] = 0.0
    raw[-3:] = raw[0]
    blobs = [vectors.quantize_vector(row) for row in raw]
    # Explicit malformed/nonpositive scales preserve legacy positive zero,
    # including a negative payload; finite subnormals preserve float32 casts.
    blobs[3] = struct.pack("<f", -1.0) + b"\x80" * dim
    blobs[4] = struct.pack("<f", -0.0) + b"\xff" * dim
    blobs[5] = struct.pack("<f", np.nextafter(np.float32(0), np.float32(1))) + b"\x7f" * dim
    # Mixed block fallback and non-finite fallback agree with old row decode.
    blobs[540] = raw[540].tobytes()
    blobs[1030] = struct.pack("<f", float("nan")) + b"\x01" * dim
    try:
        conn.executemany("INSERT INTO vectors VALUES (?, 'image', ?, ?)",
                         [(i * 3 + 1, dim, blob) for i, blob in enumerate(blobs)])
        expected = np.vstack([vectors.dequantize_vector(blob, dim) for blob in blobs]).astype(np.float32)
        monkeypatch.setenv("AUTOFIND_STREAM_IMAGE_SEARCH", "0")
        ids, matrix = store_image_vectors.image_index(conn)
        assert ids.tolist() == [i * 3 + 1 for i in range(len(blobs))]
        assert matrix.flags.c_contiguous
        assert matrix.tobytes() == expected.tobytes()
        for q in (raw[0], raw[1], np.zeros(dim, np.float32)):
            actual = store_image_vectors.top_k(ids, matrix, q, 30)
            expected_hits = store_image_vectors.top_k(ids, expected, q, 30)
            assert [i for i, score in actual] == [i for i, score in expected_hits]
            np.testing.assert_array_equal([score for i, score in actual],
                                          [score for i, score in expected_hits])
    finally:
        conn.close()

@pytest.mark.parametrize("early_legacy", [False, True])
def test_large_batch_stream_guard_and_late_mixed_rows(tmp_path, monkeypatch, early_legacy):
    conn = sqlite3.connect(tmp_path / "vectors.db")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE vectors(owner_id INTEGER, owner_type TEXT, dim INTEGER, vec BLOB)")
    dim, count = 8, 4609
    rng = np.random.default_rng(2027)
    raw = rng.standard_normal((count, dim), dtype=np.float32)
    raw[-8:] = raw[0]
    blobs = [vectors.quantize_vector(row) for row in raw]
    # First block stays current-format unless explicitly testing scalar fallback.
    legacy_at = 17 if early_legacy else 4300
    blobs[legacy_at] = raw[legacy_at].tobytes()
    blobs[4099] = struct.pack("<f", float("nan")) + b"\x01" * dim
    blobs[4100] = struct.pack("<f", -0.0) + b"\xff" * dim
    conn.executemany("INSERT INTO vectors VALUES (?, 'image', ?, ?)",
                     [(i // 2, dim, blob) for i, blob in enumerate(blobs)])
    conn.execute("INSERT INTO vectors VALUES (?, 'chunk', ?, ?)", (0, dim, blobs[0]))
    conn.commit()
    original = store_image_vectors._batch_stream_image_index
    calls = []

    def tracked(*args):
        calls.append(True)
        return original(*args)

    monkeypatch.setattr(store_image_vectors, "_batch_stream_image_index", tracked)
    try:
        monkeypatch.setenv("AUTOFIND_STREAM_IMAGE_SEARCH", "0")
        expected_ids, expected_matrix = store_image_vectors.image_index(conn, dim)
        for mode in (None, "auto", "1"):
            calls.clear()
            if mode is None:
                monkeypatch.delenv("AUTOFIND_STREAM_IMAGE_SEARCH", raising=False)
            else:
                monkeypatch.setenv("AUTOFIND_STREAM_IMAGE_SEARCH", mode)
            ids, matrix = store_image_vectors.image_index(conn, dim)
            assert bool(calls) == (mode is not None and not early_legacy)
            np.testing.assert_array_equal(ids, expected_ids)
            assert matrix.flags.c_contiguous
            assert matrix.tobytes() == expected_matrix.tobytes()
            for q in (raw[0], raw[1], np.zeros(dim, np.float32)):
                scores = store_image_vectors.top_k(ids, matrix, q, 30)
                reference = store_image_vectors.top_k(expected_ids, expected_matrix, q, 30)
                assert repr(scores) == repr(reference)
        # A late malformed width must still fail instead of truncating rows.
        conn.execute("INSERT INTO vectors VALUES (?, 'image', ?, ?)", (9999, dim, b"\0" * 11))
        for mode in ("0", "auto", "1"):
            monkeypatch.setenv("AUTOFIND_STREAM_IMAGE_SEARCH", mode)
            with pytest.raises(ValueError):
                store_image_vectors.image_index(conn, dim)
    finally:
        conn.close()


@pytest.mark.parametrize("hint", [4096, 10000, None])
def test_auto_batch_count_is_only_a_hint(tmp_path, monkeypatch, hint):
    conn = sqlite3.connect(tmp_path / "vectors.db")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE vectors(owner_id INTEGER, owner_type TEXT, dim INTEGER, vec BLOB)")
    q = np.arange(8, dtype=np.float32)
    conn.executemany("INSERT INTO vectors VALUES (?, 'image', 8, ?)",
                     [(i, vectors.quantize_vector(q+i)) for i in range(5000)])

    class HintCursor:
        def fetchone(self):
            return (hint,)

        def close(self):
            pass

    class HintConnection:
        def execute(self, sql, params=()):
            if sql.startswith("SELECT COUNT(*)"):
                if hint is None:
                    raise sqlite3.OperationalError("optional count unavailable")
                return HintCursor()
            return conn.execute(sql, params)

    try:
        monkeypatch.setenv("AUTOFIND_STREAM_IMAGE_SEARCH", "0")
        expected_ids, expected_matrix = store_image_vectors.image_index(conn, 8)
        monkeypatch.setenv("AUTOFIND_STREAM_IMAGE_SEARCH", "auto")
        ids, matrix = store_image_vectors.image_index(HintConnection(), 8)
        np.testing.assert_array_equal(ids, expected_ids)
        assert matrix.flags.c_contiguous
        assert matrix.tobytes() == expected_matrix.tobytes()
    finally:
        conn.close()


@pytest.mark.parametrize("stream", ["0", "1", "auto"])
def test_required_source_preserves_matrix_and_skips_unrelated_invalid_rows(tmp_path, monkeypatch, stream):
    monkeypatch.setenv("AUTOFIND_STREAM_IMAGE_SEARCH", stream)
    conn = sqlite3.connect(tmp_path / "vectors.db")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE vectors(owner_id INTEGER, owner_type TEXT, dim INTEGER, vec BLOB)")
    q = np.arange(8, dtype=np.float32)
    try:
        conn.executemany("INSERT INTO vectors VALUES (?, 'image', 8, ?)",
                         [(i, vectors.quantize_vector(q+i)) for i in range(1, 2001)])
        conn.execute("INSERT INTO vectors VALUES (9000, 'chunk', 8, ?)", (q.tobytes(),))
        expected_ids, expected_matrix = store_image_vectors.image_index(conn)
        ids, matrix = store_image_vectors.image_index(conn, required_image_id=1700)
        np.testing.assert_array_equal(ids, expected_ids)
        assert matrix.tobytes() == expected_matrix.tobytes()
        for source in (0, 9000, 9001):
            ids, matrix = store_image_vectors.image_index(conn, required_image_id=source)
            assert not len(ids) and matrix.size == 0
        # Width restriction is applied to source eligibility as well.
        conn.execute("INSERT INTO vectors VALUES (9001, 'image', 4, ?)", (q[:4].tobytes(),))
        ids, matrix = store_image_vectors.image_index(conn, dim=8, required_image_id=9001)
        assert not len(ids) and matrix.size == 0
        # The unavailable source has no meaningful related results. A
        # present source still raises the original mixed-width validation.
        ids, matrix = store_image_vectors.image_index(conn, required_image_id=9002)
        assert not len(ids) and matrix.size == 0
        with pytest.raises(ValueError):
            store_image_vectors.image_index(conn, required_image_id=1)
    finally:
        conn.close()
