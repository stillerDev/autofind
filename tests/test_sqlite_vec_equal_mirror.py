"""Identical image mirror embeddings need no writes; stale rows still repair."""
from __future__ import annotations

import sqlite3

import numpy as np
import pytest

from core import vectors
from core.store import Store, _mirror_image_vectors

pytestmark = pytest.mark.skipif(not vectors.available(), reason="optional sqlite-vec unavailable")


def test_equal_vec_rows_do_not_write_and_repair_under_transaction():
    conn = sqlite3.connect(":memory:")
    try:
        if not vectors.load(conn):
            pytest.skip("sqlite-vec extension unavailable")
        conn.execute("CREATE VIRTUAL TABLE vec_images_3 USING vec0(image_id INTEGER PRIMARY KEY, embedding FLOAT[3])")
        a = np.array([1., 2., 3.], dtype=np.float32).tobytes()
        b = np.array([3., 2., 1.], dtype=np.float32).tobytes()
        vectors.upsert_vec_rows(conn, "vec_images_3", "image_id", [(1, a), (2, a)])
        conn.commit()
        before = conn.total_changes
        vectors.upsert_vec_rows(conn, "vec_images_3", "image_id", [(1, a), (2, a)], skip_equal=True)
        assert conn.in_transaction and conn.total_changes == before
        vectors.upsert_vec_rows(conn, "vec_images_3", "image_id", [(1, b), (3, b)], skip_equal=True)
        assert conn.execute("SELECT image_id,embedding FROM vec_images_3 ORDER BY image_id").fetchall() == [(1, b), (2, a), (3, b)]
        conn.rollback()
        assert conn.execute("SELECT image_id,embedding FROM vec_images_3 ORDER BY image_id").fetchall() == [(1, a), (2, a)]
    finally:
        conn.close()


@pytest.mark.parametrize("bounded", ["0", "1"])
def test_mirror_reopen_and_stale_missing_repair(tmp_path, monkeypatch, bounded):
    monkeypatch.setenv("AUTOFIND_BOUNDED_IMAGE_MIRROR", bounded)
    path = tmp_path / "index.db"
    a = np.array([1., 2., 3.], dtype=np.float32)
    b = np.array([3., 2., 1.], dtype=np.float32)
    with Store(path, dim=3) as store:
        store.conn.executemany("INSERT INTO vectors(owner_type,owner_id,dim,vec) VALUES('image',?,3,?)",
                               [(1, vectors.quantize_vector(a)), (2, b.tobytes())])
        store.commit()
    with Store(path, dim=3, vector_backend="sqlite-vec") as store:
        assert store._image_vec_backend == "sqlite-vec"
        expected = [tuple(row) for row in store.conn.execute("SELECT image_id,embedding FROM vec_images_3 ORDER BY image_id")]
        scores = store.knn_images(a, 2)
        before = store.conn.total_changes
        _mirror_image_vectors(store.conn)
        assert store.conn.total_changes == before
        assert store.conn.in_transaction
        store.commit()
        store.conn.execute("DELETE FROM vec_images_3 WHERE image_id=1")
        store.conn.execute("UPDATE vec_images_3 SET embedding=? WHERE image_id=2", (a.tobytes(),))
        store.commit()
    with Store(path, dim=3, vector_backend="sqlite-vec") as store:
        assert [tuple(row) for row in store.conn.execute("SELECT image_id,embedding FROM vec_images_3 ORDER BY image_id")] == expected
        assert store.knn_images(a, 2) == scores


def test_equal_mirror_still_holds_writer_lock_and_empty_input_does_not(tmp_path):
    path = tmp_path / "vectors.db"
    first = sqlite3.connect(path)
    second = sqlite3.connect(path, timeout=0)
    try:
        if not vectors.load(first) or not vectors.load(second):
            pytest.skip("sqlite-vec extension unavailable")
        first.execute("CREATE VIRTUAL TABLE vec_images_3 USING vec0(image_id INTEGER PRIMARY KEY, embedding FLOAT[3])")
        a = np.array([1., 2., 3.], dtype=np.float32).tobytes()
        first.execute("INSERT INTO vec_images_3 VALUES(1,?)", (a,))
        first.commit()
        vectors.upsert_vec_rows(first, "vec_images_3", "image_id", [], skip_equal=True)
        assert not first.in_transaction
        vectors.upsert_vec_rows(first, "vec_images_3", "image_id", [(1, a)], skip_equal=True)
        assert first.in_transaction
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            second.execute("UPDATE vec_images_3 SET embedding=? WHERE image_id=1", (a,))
        first.rollback()
        second.execute("UPDATE vec_images_3 SET embedding=? WHERE image_id=1", (a,))
        second.rollback()
    finally:
        first.close()
        second.close()
