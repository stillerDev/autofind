"""SQLite-backed image vector reads used by the Store facade."""

from __future__ import annotations

import os
import sqlite3
from itertools import chain

from . import vectors as vecstore
from .lazynp import np

_BATCH_ROWS = 512
_AUTO_STREAM_ROWS = 4096


def _decode_image_block(rows):
    """Exact batched i8 decode; legacy/malformed rows keep the scalar rules."""
    width = int(rows[0]["dim"])
    if (len(rows) >= 16 and 0 < width <= 4096 and width + 4 != width * 4
            and all(int(row["dim"]) == width and len(row["vec"]) == width + 4
                    for row in rows)):
        raw = b"".join(row["vec"] for row in rows)
        record = np.dtype([("peak", "<f4"), ("payload", "i1", (width,))])
        packed = np.frombuffer(raw, dtype=record)
        peaks = packed["peak"]
        # Scalar decode divides the Python float (double precision) by 127,
        # then NumPy casts the scalar to float32 before multiplying.
        if np.isfinite(peaks).all():
            scales = (peaks.astype(np.float64) / 127.0).astype(np.float32)
            nonpositive = peaks <= 0.0
            scales[nonpositive] = 0.0
            matrix = packed["payload"].astype(np.float32)
            matrix *= scales[:, None]
            matrix[nonpositive] = 0.0
            return matrix
    return np.vstack([vecstore.dequantize_vector(row["vec"], int(row["dim"])) for row in rows])


def image_index(
    conn: sqlite3.Connection,
    dim: int | None = None,
    *, required_image_id: int | None = None,
):
    """Load image vectors of one optional width from their SQLite source rows.

    Mode 0 retains the eager default, 1 uses the low-memory stream (batching
    modern homogeneous prefixes), and explicit auto can trade a little read
    time for lower peak memory on large modern corpora.
    Similarity requires an embedded source. The optional source predicate is
    evaluated within the matrix SELECT; a present source retains full validation.
    """
    mode = os.environ.get("AUTOFIND_STREAM_IMAGE_SEARCH", "0")
    if mode == "1":
        return _stream_image_index(conn, dim, required_image_id=required_image_id)
    where = "WHERE owner_type='image'"
    params: tuple = ()
    if dim is not None:
        where += " AND dim = ?"
        params = (dim,)
    if required_image_id is not None:
        where += " AND EXISTS (SELECT 1 FROM vectors WHERE owner_type='image' AND owner_id=?"
        params += (required_image_id,)
        if dim is not None:
            where += " AND dim=?"
            params += (dim,)
        where += ")"
    cursor = conn.execute(f"SELECT owner_id AS id, dim, vec FROM vectors {where} ORDER BY owner_id", params)
    try:
        if mode == "auto":
            rows = cursor.fetchmany(_BATCH_ROWS)
            if len(rows) >= _BATCH_ROWS:
                # Older mixed float/quantized corpora decode faster on the
                # legacy row-list path. Newly indexed homogeneous i8 blocks
                # benefit from bounded reads without that throughput penalty.
                if _batchable_prefix(rows):
                    try:
                        count_cursor = conn.execute(f"SELECT COUNT(*) FROM vectors {where}", params)
                        try:
                            expected = int(count_cursor.fetchone()[0])
                        finally:
                            count_cursor.close()
                    except sqlite3.Error:
                        pass  # the allocation hint is optional
                    else:
                        if expected >= _AUTO_STREAM_ROWS:
                            return _batch_stream_image_index(cursor, rows, expected)
                rows.extend(cursor.fetchall())
        else:
            rows = cursor.fetchall()
    finally:
        cursor.close()
    if not rows:
        return np.zeros(0, dtype=np.int64), np.zeros((0, dim or 1), dtype=np.float32)
    ids = np.array([row["id"] for row in rows], dtype=np.int64)
    if len(rows) < _BATCH_ROWS:
        matrix = _decode_image_block(rows)
    else:
        first = _decode_image_block(rows[:_BATCH_ROWS])
        matrix = np.empty((len(rows), first.shape[1]), dtype=np.float32)
        matrix[:len(first)] = first
        for start in range(_BATCH_ROWS, len(rows), _BATCH_ROWS):
            block = _decode_image_block(rows[start:start + _BATCH_ROWS])
            if block.shape[1] != matrix.shape[1]:
                raise ValueError("inconsistent image vector widths")
            matrix[start:start + len(block)] = block
    return ids, matrix


def _batchable_prefix(rows) -> bool:
    width = int(rows[0]["dim"])
    return (0 < width <= 4096 and width + 4 != width * 4
            and all(int(row["dim"]) == width and len(row["vec"]) == width + 4 for row in rows))


def _batch_stream_image_index(cursor, prefix, expected: int):
    """Existing exact block decoding into a single contiguous output matrix.

    The count is only a capacity hint; the already-open cursor's rows and
    ordering are canonical even if a concurrent writer changes the count.
    """
    first = _decode_image_block(prefix)
    width = first.shape[1]
    capacity = max(expected, len(prefix))
    matrix = np.empty((capacity, width), dtype=np.float32)
    ids = np.empty(capacity, dtype=np.int64)
    count = 0

    def append(rows, block):
        nonlocal capacity, count, matrix, ids
        if block.shape[1] != width:
            raise ValueError("inconsistent image vector widths")
        end = count + len(rows)
        if end > capacity:
            capacity = max(capacity * 2, end)
            new_ids = np.empty(capacity, dtype=np.int64)
            new_matrix = np.empty((capacity, width), dtype=np.float32)
            new_ids[:count] = ids[:count]
            new_matrix[:count] = matrix[:count]
            ids, matrix = new_ids, new_matrix
        ids[count:end] = [row["id"] for row in rows]
        matrix[count:end] = block
        count = end

    append(prefix, first)
    prefix.clear()
    while rows := cursor.fetchmany(_BATCH_ROWS):
        append(rows, _decode_image_block(rows))
    return ids[:count], matrix[:count]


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


def _stream_image_index(conn: sqlite3.Connection, dim: int | None, *,
                        required_image_id: int | None = None):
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
    if required_image_id is not None:
        where += " AND EXISTS (SELECT 1 FROM vectors WHERE owner_type='image' AND owner_id=?"
        params += (required_image_id,)
        if dim is not None:
            where += " AND dim=?"
            params += (dim,)
        where += ")"
    expected = int(conn.execute(f"SELECT COUNT(*) FROM vectors {where}", params).fetchone()[0])
    cursor = conn.execute(f"SELECT owner_id AS id, dim, vec FROM vectors {where} ORDER BY owner_id", params)
    try:
        prefix = cursor.fetchmany(_BATCH_ROWS)
        if not prefix:
            return np.zeros(0, dtype=np.int64), np.zeros((0, dim or 1), dtype=np.float32)
        if expected >= _AUTO_STREAM_ROWS and _batchable_prefix(prefix):
            return _batch_stream_image_index(cursor, prefix, expected)
        first = prefix[0]
        first_vector = vecstore.dequantize_vector(first["vec"], int(first["dim"]))
        width = int(first_vector.shape[0])
        capacity = max(1, expected)
        ids = np.empty(capacity, dtype=np.int64)
        matrix = np.empty((capacity, width), dtype=np.float32)
        ids[0] = int(first["id"])
        matrix[0] = first_vector
        count = 1
        rows = chain(prefix[1:], cursor)
        del prefix
        for row in rows:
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
