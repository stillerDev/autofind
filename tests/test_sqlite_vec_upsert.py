"""Real optional sqlite-vec mirror regressions; no external index required."""
from __future__ import annotations

import sqlite3

import numpy as np
import pytest

from core import vectors
from core.store import Store, _image_vec_write, prepare_vectors

pytestmark = pytest.mark.skipif(not vectors.available(), reason="optional sqlite-vec not installed")

A = np.array([1.0, 0.0, 0.0], dtype=np.float32)
B = np.array([0.0, 1.0, 0.0], dtype=np.float32)


def vec_connection(path=":memory:"):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    if not vectors.load(conn):
        conn.close()
        pytest.skip("sqlite-vec extension could not load")
    return conn


def test_chunk_upsert_replaces_existing_and_rolls_back():
    conn = vec_connection()
    try:
        vectors.create(conn, 3)
        vectors.insert_chunks(conn, [(11, A), (12, B)])
        conn.commit()
        vectors.insert_chunks(conn, [(11, B), (13, A)])
        assert vectors.count(conn) == 3
        assert vectors.knn(conn, A, 3)[0][0] == 13
        conn.rollback()
        assert vectors.count(conn) == 2
        assert vectors.knn(conn, A, 2)[0][0] == 11
    finally:
        conn.close()


def test_image_upsert_replaces_existing_and_rolls_back():
    conn = vec_connection()
    try:
        _image_vec_write(conn, 11, A)
        _image_vec_write(conn, 12, B)
        conn.commit()
        _image_vec_write(conn, 11, B)
        row = conn.execute("SELECT embedding FROM vec_images_3 WHERE image_id=11").fetchone()
        np.testing.assert_array_equal(np.frombuffer(row[0], dtype=np.float32), B)
        conn.rollback()
        row = conn.execute("SELECT embedding FROM vec_images_3 WHERE image_id=11").fetchone()
        np.testing.assert_array_equal(np.frombuffer(row[0], dtype=np.float32), A)
    finally:
        conn.close()


def test_writable_reopen_image_mirror_twice_preserves_exact_rank(tmp_path):
    path = tmp_path / "index.db"
    store = Store(path, dim=3)
    try:
        store.conn.executemany(
            "INSERT INTO vectors(owner_type,owner_id,dim,vec) VALUES('image',?,3,?)",
            [(11, vectors.quantize_vector(A)), (12, vectors.quantize_vector(B))],
        )
        store.commit()
    finally:
        store.close()
    # Invoke the actual writable-open preparation on independent connections;
    # explicitly close even on failure so Windows temp directories are safe.
    for _ in range(2):
        conn = vec_connection(path)
        try:
            assert prepare_vectors(conn, 3, writable=True) == "sqlite-vec"
            conn.commit()
            rows = conn.execute(
                "SELECT image_id,distance FROM vec_images_3 WHERE embedding MATCH ? AND k=2",
                (vectors.serialize(A),),
            ).fetchall()
            assert [int(row[0]) for row in rows] == [11, 12]
            assert float(rows[0][1]) == pytest.approx(0.0)
        finally:
            conn.close()

    for _ in range(2):
        reopened = Store(path, dim=3, vector_backend="sqlite-vec")
        try:
            assert reopened._image_vec_backend == "sqlite-vec"
            assert [row[0] for row in reopened.knn_images(A, 2)] == [11, 12]
            assert reopened.knn_images(A, 2)[0][1] == pytest.approx(1.0)
        finally:
            reopened.close()


def test_chunk_migration_repeats_and_keeps_caller_transaction(tmp_path):
    path = tmp_path / "index.db"
    store = Store(path, dim=3)
    try:
        store.conn.execute(
            "INSERT INTO vectors(id,owner_type,owner_id,dim,vec) VALUES(11,'chunk',9,3,?)",
            (vectors.quantize_vector(A),),
        )
        store.commit()
    finally:
        store.close()
    conn = vec_connection(path)
    try:
        vectors.create(conn, 3)
        vectors.migrate_from_blobs(conn, 3, batch=1)
        conn.commit()
        conn.execute("UPDATE vectors SET vec=? WHERE id=11", (vectors.quantize_vector(B),))
        vectors.migrate_from_blobs(conn, 3, batch=1)
        assert vectors.knn(conn, B, 1)[0][1] == pytest.approx(1.0)
        conn.rollback()
        assert vectors.knn(conn, A, 1)[0][1] == pytest.approx(1.0)
        assert bytes(conn.execute("SELECT vec FROM vectors WHERE id=11").fetchone()[0]) == vectors.quantize_vector(A)
    finally:
        conn.close()
