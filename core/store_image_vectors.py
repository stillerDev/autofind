"""SQLite-backed image vector reads used by the Store facade."""

from __future__ import annotations

import sqlite3

from . import vectors as vecstore
from .lazynp import np


def image_index(
    conn: sqlite3.Connection,
    dim: int | None = None,
):
    """Load image vectors of one optional width from their SQLite source rows."""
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
