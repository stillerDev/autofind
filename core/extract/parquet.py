"""Bounded Parquet reader: rows become searchable ``column = value`` lines.

Parquet is a columnar container, so a byte sniff would find nothing useful.
pyarrow is optional: when it is absent the file is simply not extracted, and a
missing or corrupt file never aborts an indexing run.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

MAX_ROWS = 200
MAX_COLUMNS = 80
MAX_CELL = 160
_LARGE_BATCH_BYTES = 4 * 1024 * 1024


def extract_parquet(path: str | Path, max_bytes: int = 20 * 1024 * 1024) -> str:
    try:
        import pyarrow.parquet as pq
    except (ImportError, OSError):
        logging.getLogger(__name__).debug("pyarrow is not installed; parquet skipped")
        return ""
    try:
        parquet = pq.ParquetFile(str(path))
        columns = parquet.schema.names[:MAX_COLUMNS]
        lines: list[str] = []
        for batch in parquet.iter_batches(batch_size=64, columns=columns):
            bounded = (os.environ.get("AUTOFIND_STREAM_PARQUET_ROWS", "0") == "1"
                       and batch.nbytes >= _LARGE_BATCH_BYTES)
            if bounded:
                # A RecordBatch slice shares Arrow buffers. Convert one row
                # at a time instead of retaining every large Python cell.
                rows = (row for i in range(batch.num_rows)
                        for row in batch.slice(i, 1).to_pylist())
            else:
                rows = iter(batch.to_pylist())
            done = False
            for row in rows:
                if done:
                    continue  # Validate the same batch's remaining values.
                cells = [
                    f"{key} = {str(value)[:MAX_CELL]}"
                    for key, value in row.items()
                    if value is not None
                ]
                if cells:
                    lines.append(" | ".join(cells))
                if len(lines) >= MAX_ROWS:
                    if not bounded:
                        break
                    done = True
            if len(lines) >= MAX_ROWS:
                break
        return "\n".join(lines)[:max_bytes]
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "parquet read failed: %s: %s", type(exc).__name__, exc
        )
        return ""
