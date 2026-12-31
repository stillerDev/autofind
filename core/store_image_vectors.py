"""SQLite-backed image vector reads used by the Store facade."""

from __future__ import annotations

import os
import sqlite3

from . import vectors as vecstore
from .lazynp import np


def image_index(
    conn: sqlite3.Connection,
    dim: int | None = None,
):
    """Load image vectors of one optional width from their SQLite source rows."""
    if os.environ.get("AUTOFIND_STREAM_IMAGE_SEARCH", "0") == "1":
        return _stream_image_index(conn, dim)
    sql = "SELECT owner_id AS id, dim, vec FROM vectors WHERE owner_type='image'"
    params: tuple = ()
    if dim is not None:
        sql += " AND dim = ?"
        params = (dim,)
    rows = conn.execute(sql + " ORDER BY owner_id", params).fetchall()
    if not rows:
        return np.zeros(0, dtype=np.int64), np.zeros((0, dim or 1), dtype=np.float32)
    ids = np.array([row["id"] for row in rows], dtype=np.int64)
    matrix = np.vstack(
        [vecstore.dequantize_vector(row["vec"], int(row["dim"])) for row in rows]
    ).astype(np.float32)
    return ids, matrix


def top_k(ids, matrix, query, limit: int) -> list[tuple[int, float]]:
    if not len(ids) or matrix.size == 0:
        return []
    if matrix.shape[1] != query.shape[0]:
        return []
    scores = matrix @ query.astype(np.float32)
    take = min(limit, len(ids))
    top = np.argpartition(-scores, take - 1)[:take]
    top = top[np.argsort(-scores[top])]
    return [(int(ids[i]), float(scores[i])) for i in top]


def search_blob_vectors(
    conn: sqlite3.Connection,
    query,
    limit: int,
) -> list[tuple[int, float]]:
    ids, matrix = image_index(conn, dim=int(query.shape[0]))
    return top_k(ids, matrix, query, limit)


def _stream_image_index(conn: sqlite3.Connection, dim: int | None):
    """Fill one contiguous matrix, avoiding row lists and vstack/astype copies.

    Final matrix shape and dtype are exactly legacy's. It is important to run
    the same full matvec: tiled BLAS reductions can differ by one float ULP,
    shifting equal-score ordering. The count is only an allocation hint; if
    rows changed between reads the cursor's actual order/count wins.
    """
    where = "WHERE owner_type='image'"
    params: tuple = ()
    if dim is not None:
        where += " AND dim = ?"
        params = (dim,)
    expected = int(conn.execute(f"SELECT COUNT(*) FROM vectors {where}", params).fetchone()[0])
    cursor = conn.execute(f"SELECT owner_id AS id, dim, vec FROM vectors {where} ORDER BY owner_id", params)
    try:
        first = cursor.fetchone()
        if first is None:
            return np.zeros(0, dtype=np.int64), np.zeros((0, dim or 1), dtype=np.float32)
        first_vector = vecstore.dequantize_vector(first["vec"], int(first["dim"]))
        width = int(first_vector.shape[0])
        capacity = max(1, expected)
        ids = np.empty(capacity, dtype=np.int64)
        matrix = np.empty((capacity, width), dtype=np.float32)
        ids[0] = int(first["id"])
        matrix[0] = first_vector
        count = 1
        for row in cursor:
            vector = vecstore.dequantize_vector(row["vec"], int(row["dim"]))
            if vector.shape != (width,):
                # The legacy vstack rejects mixed dimensions as well.
                raise ValueError("inconsistent image vector widths")
            if count == capacity:
                # A concurrent insert can make the allocation hint stale.
                capacity = max(capacity * 2, count + 1)
                new_ids = np.empty(capacity, dtype=np.int64)
                new_matrix = np.empty((capacity, width), dtype=np.float32)
                new_ids[:count] = ids
                new_matrix[:count] = matrix
                ids, matrix = new_ids, new_matrix
            ids[count] = int(row["id"])
            matrix[count] = vector
            count += 1
        return ids[:count], matrix[:count]
    finally:
        cursor.close()
