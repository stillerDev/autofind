"""Streaming vector pack must preserve exact v4 bytes and search output."""

import sqlite3

import numpy as np
import pytest

from core import vectors


@pytest.mark.parametrize("dim", [8, 100, 384])
def test_stream_pack_identical_to_legacy(tmp_path, monkeypatch, dim):
    db = tmp_path / "vectors.db"
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE vectors(id INTEGER PRIMARY KEY, owner_type TEXT, vec BLOB)")
    rng = np.random.default_rng(dim)
    source = rng.standard_normal((130, dim), dtype=np.float32)
    source /= np.linalg.norm(source, axis=1, keepdims=True)
    # Quantized and legacy rows, duplicate patterns, cross-format
    # dequantized-equivalent rows, signed-zero/NaN bit patterns and invalid
    # vector length which the legacy builder represents by a zero row.
    original = [row.tobytes() if i%2 else vectors.quantize_vector(row)
                for i, row in enumerate(source)]
    original += [vectors.dequantize_vector(original[0], dim).tobytes(),
                 original[0], original[3], np.zeros(dim, np.float32).tobytes(),
                 vectors.quantize_vector(np.zeros(dim, np.float32)),
                 np.r_[-0.0, np.zeros(dim-1)].astype(np.float32).tobytes(),
                 np.r_[np.nan, np.zeros(dim-1)].astype(np.float32).tobytes(),
                 b"\0" * (dim + 3)]
    try:
        conn.executemany("INSERT INTO vectors VALUES (?, 'chunk', ?)",
                         [(i*2+10, blob) for i, blob in enumerate(original)])
        conn.execute("INSERT INTO vectors VALUES(1, 'image', ?)", (original[0],))
        conn.commit()
        monkeypatch.setenv("AUTOFIND_STREAM_VECTOR_PACK","0")
        old = vectors.build_pack(conn, db, dim)
        assert old is not None
        expected = old.path.read_bytes()
        ranks = [old.search(q, 20) for q in source[:10]]
        old.close()
        monkeypatch.setenv("AUTOFIND_STREAM_VECTOR_PACK","1")
        new = vectors.build_pack(conn, db, dim)
        assert new is not None
        try:
            assert new.path.read_bytes() == expected
            for q, expected_rank in zip(source[:10], ranks):
                actual = new.search(q, 20)
                assert [fid for fid, score in actual] == [fid for fid, score in expected_rank]
                np.testing.assert_array_equal(
                    [score for fid, score in actual], [score for fid, score in expected_rank]
                )
        finally:
            new.close()
    finally:
        conn.close()
