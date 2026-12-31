from __future__ import annotations

import sqlite3
import struct

import numpy as np
import pytest

from core import vectors
from core.store import Store, _mirror_image_vectors


def _connection():
    conn = sqlite3.connect(":memory:")
    if not vectors.load(conn):
        conn.close()
        pytest.skip("sqlite-vec extension unavailable")
    conn.execute("CREATE TABLE vectors(owner_type TEXT, owner_id INTEGER, dim INTEGER, vec BLOB)")
    return conn


def _seed(conn, rows=1105):
    rng = np.random.default_rng(42)
    payload = []
    for dim, count in ((8, rows), (3, 5)):
        for owner in range(count):
            v = rng.standard_normal(dim, dtype=np.float32)
            blob = v.tobytes() if owner % 2 else vectors.quantize_vector(v)
            payload.append(("image", owner + 1, dim, blob))
    payload.append(("chunk", 30000, 8, bytes(32)))
    conn.executemany("INSERT INTO vectors(owner_type,owner_id,dim,vec) VALUES(?,?,?,?)", payload)
    conn.commit()


def test_image_mirror_bounded_exact_dimensions_and_knn(monkeypatch, tmp_path):
    expected = {}
    for mode in ("0", "1"):
        monkeypatch.setenv("AUTOFIND_BOUNDED_IMAGE_MIRROR", mode)
        db = tmp_path / f"index-{mode}.db"
        with Store(db, dim=8, ram_bm25=False) as store:
            if not vectors.load(store.conn):
                pytest.skip("sqlite-vec extension unavailable")
            # Include both quantized and legacy float rows, multiple widths,
            # and owner_id duplicates across dimensions but not within them.
            _seed(store.conn)
        with Store(db, dim=8, vector_backend="sqlite-vec", ram_bm25=False) as store:
            assert store._image_vec_backend == "sqlite-vec"
            for dim in (8, 3):
                rows = store.conn.execute(
                    f"SELECT image_id, embedding FROM vec_images_{dim} ORDER BY image_id"
                ).fetchall()
                actual = ([tuple(row) for row in rows], store.knn_images(np.ones(dim, dtype=np.float32), 5))
                if mode == "0":
                    expected[dim] = actual
                else:
                    assert actual == expected[dim]


def test_image_mirror_does_not_commit_outer_transaction(monkeypatch):
    monkeypatch.setenv("AUTOFIND_BOUNDED_IMAGE_MIRROR", "1")
    conn = _connection()
    try:
        conn.execute("INSERT INTO vectors VALUES('image',1,3,?)", (bytes(12),))
        _mirror_image_vectors(conn)
        assert conn.in_transaction
        assert conn.execute("SELECT COUNT(*) FROM vec_images_3").fetchone()[0] == 1
        conn.rollback()
        assert conn.execute("SELECT COUNT(*) FROM vectors").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='vec_images_3'").fetchone()[0] == 0
    finally:
        conn.close()


def test_image_mirror_late_invalid_blob_rolls_back_dimension(monkeypatch):
    monkeypatch.setenv("AUTOFIND_BOUNDED_IMAGE_MIRROR", "1")
    conn = _connection()
    try:
        conn.executemany("INSERT INTO vectors VALUES('image',?,3,?)", ((i,bytes(12)) for i in range(1,1050)))
        conn.execute("INSERT INTO vectors VALUES('image',1050,3,?)", (b"x",))
        conn.commit()
        # User's surrounding transaction must remain intact on a late failure.
        conn.execute("INSERT INTO vectors VALUES('chunk',9999,3,?)", (bytes(12),))
        with pytest.raises(struct.error):
            _mirror_image_vectors(conn)
        assert conn.in_transaction
        assert conn.execute("SELECT COUNT(*) FROM vec_images_3").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM vectors WHERE owner_type='chunk'").fetchone()[0] == 1
        conn.rollback()
        assert conn.execute("SELECT COUNT(*) FROM vectors WHERE owner_type='chunk'").fetchone()[0] == 0
    finally:
        conn.close()
