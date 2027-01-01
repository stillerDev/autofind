"""Bounded Parquet reader: rows become searchable ``column = value`` lines.

Parquet is a columnar container, so a byte sniff would find nothing useful.
pyarrow is optional: when it is absent the file is simply not extracted, and a
missing or corrupt file never aborts an indexing run.
"""

from __future__ import annotations

import logging
import os
import sys
from array import array
from pathlib import Path

MAX_ROWS = 200
MAX_COLUMNS = 80
MAX_CELL = 160
_LARGE_BATCH_BYTES = 4 * 1024 * 1024


def _prefix_string_array(pa, column):
    """Copy only a UTF8-safe display prefix using Arrow's validated buffers."""
    column.validate(full=True)
    bitmap, offsets_buffer, values_buffer = column.buffers()
    wide = pa.types.is_large_string(column.type)
    offset_code = "q" if wide else "i"
    offsets = memoryview(offsets_buffer).cast(offset_code)
    values = memoryview(values_buffer).cast("B")
    valid = memoryview(bitmap).cast("B") if bitmap is not None else None
    new_offsets = array(offset_code, [0])
    new_values = bytearray()
    new_valid = bytearray((len(column) + 7) // 8) if valid is not None else None
    for i in range(len(column)):
        row = column.offset + i
        if valid is None or valid[row // 8] & (1 << (row % 8)):
            if new_valid is not None:
                new_valid[i // 8] |= 1 << (i % 8)
            start, end = offsets[row], offsets[row + 1]
            # Four UTF8 bytes per Unicode code point, then the original Python
            # character slice. Keep a complete code-point prefix.
            cut = min(end, start + MAX_CELL * 4)
            while cut < end and values[cut] & 0xC0 == 0x80:
                cut -= 1
            new_values.extend(values[start:cut])
        new_offsets.append(len(new_values))
    prefix = pa.Array.from_buffers(
        column.type, len(column),
        [pa.py_buffer(new_valid) if new_valid is not None else None,
         pa.py_buffer(new_offsets), pa.py_buffer(new_values)],
        null_count=column.null_count,
    )
    prefix.validate(full=True)
    return prefix


def _binary_quote_suffix(data: memoryview) -> bytes:
    """One discarded byte that preserves CPython's full bytes repr quote."""
    single = False
    for start in range(0, len(data), 64 * 1024):
        tile = bytes(data[start:start + 64 * 1024])
        # Any double quote makes repr choose single quotes, regardless of
        # where a single quote occurs. Otherwise a single quote chooses double.
        if b'"' in tile:
            return b'"'
        single = single or b"'" in tile
    return b"'" if single else b'"'


def _prefix_binary_array(pa, column):
    """Copy the exact display prefix without materializing full Python bytes."""
    column.validate(full=True)
    bitmap, offsets_buffer, values_buffer = column.buffers()
    offset_code = "q" if pa.types.is_large_binary(column.type) else "i"
    offsets = memoryview(offsets_buffer).cast(offset_code)
    values = memoryview(values_buffer).cast("B")
    valid = memoryview(bitmap).cast("B") if bitmap is not None else None
    new_offsets = array(offset_code, [0])
    new_values = bytearray()
    new_valid = bytearray((len(column) + 7) // 8) if valid is not None else None
    for i in range(len(column)):
        row = column.offset + i
        if valid is None or valid[row // 8] & (1 << (row % 8)):
            if new_valid is not None:
                new_valid[i // 8] |= 1 << (i % 8)
            start, end = offsets[row], offsets[row + 1]
            if end - start > MAX_CELL:
                # Every byte contributes at least one repr character. The
                # final synthetic quote lies beyond the existing display cap,
                # but ensures the prefix uses the full original value's quote.
                new_values.extend(values[start:start + MAX_CELL])
                new_values.extend(_binary_quote_suffix(values[start:end]))
            else:
                new_values.extend(values[start:end])
        new_offsets.append(len(new_values))
    prefix = pa.Array.from_buffers(
        column.type, len(column),
        [pa.py_buffer(new_valid) if new_valid is not None else None,
         pa.py_buffer(new_offsets), pa.py_buffer(new_values)],
        null_count=column.null_count,
    )
    prefix.validate(full=True)
    return prefix


def _prefix_large_strings(batch):
    """Avoid materializing huge cells that display only MAX_CELL chars.

    Keep normal batches and unsupported Arrow types/builds on the old path.
    Validate the full arrays before cropping: invalid UTF8 outside the
    preview must still be handled by the original batch conversion.
    """
    if (batch.nbytes < _LARGE_BATCH_BYTES or type(MAX_CELL) is not int
            or MAX_CELL <= 0 or sys.byteorder != "little"):
        return batch
    try:
        import pyarrow as pa

        if len(set(batch.schema.names)) != len(batch.schema.names):
            return batch  # duplicate-name Python dict conversion stays unchanged
        arrays = list(batch.columns)
        changed = False
        binary_prefix = (os.environ.get("AUTOFIND_PARQUET_BINARY_PREFIX") == "1"
                         and sys.implementation.name == "cpython")
        for index, column in enumerate(arrays):
            if (binary_prefix and column.nbytes >= 256 * 1024
                    and (pa.types.is_binary(column.type) or pa.types.is_large_binary(column.type))):
                arrays[index] = _prefix_binary_array(pa, column)
                changed = True
            elif column.nbytes >= 256 * 1024 and (
                    pa.types.is_string(column.type) or pa.types.is_large_string(column.type)):
                # Large ASCII-only cells already decode cheaply; avoid an
                # extra Arrow array and allocator churn in that common case.
                # This sample only admits an optimization, never truncation
                # or validation by itself. A miss takes the original path.
                values = column.buffers()[2]
                if values is None or bytes(memoryview(values)[:4096]).isascii():
                    continue
                arrays[index] = _prefix_string_array(pa, column)
                changed = True
        return pa.RecordBatch.from_arrays(arrays, schema=batch.schema) if changed else batch
    except Exception:
        return batch  # original conversion retains its error semantics


def extract_parquet(path: str | Path, max_bytes: int = 20 * 1024 * 1024) -> str:
    try:
        import pyarrow.parquet as pq
    except (ImportError, OSError):
        logging.getLogger(__name__).debug("pyarrow is not installed; parquet skipped")
        return ""
    try:
        parquet = pq.ParquetFile(str(path))
        schema = parquet.schema
        # ParquetSchema.names lists leaf names without their parent paths.
        # Arrow's projection expects the full path for a nested leaf, while
        # the column cap must still count individual leaves, not whole structs.
        columns = [schema.column(index).path for index, _ in enumerate(schema.names[:MAX_COLUMNS])]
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
                rows = iter(_prefix_large_strings(batch).to_pylist())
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
