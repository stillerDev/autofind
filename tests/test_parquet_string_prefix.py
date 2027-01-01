"""Large string prefixes preserve exact row conversion including Unicode/nulls."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from core.extract import parquet

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")


@pytest.mark.parametrize("kind", ["string", "large_string"])
def test_utf8_prefixes_with_offsets_nulls_and_multibyte_boundaries(kind):
    values = ["unused", None, "a" * 639 + "\u4e2d" * 200, "\u4e2d\u6587\U0001f600" * 400,
              "\U0001f600" * 400, "", None, "trailing"]
    source = pa.array(values, type=getattr(pa, kind)()).slice(1, 6)
    prefix = parquet._prefix_string_array(pa, source)
    assert prefix.type == source.type
    assert prefix.null_count == source.null_count
    assert [None if x is None else x[:parquet.MAX_CELL] for x in prefix.to_pylist()] == [
        None if x is None else x[:parquet.MAX_CELL] for x in source.to_pylist()]
    assert prefix.nbytes < source.nbytes


def test_invalid_utf8_outside_preview_falls_back_to_original_batch(monkeypatch):
    data = "\u4e2d\u6587".encode("utf-8") + b"valid " * 100000 + b"\xff"
    offsets = pa.py_buffer((0).to_bytes(4, "little") + len(data).to_bytes(4, "little"))
    invalid = pa.Array.from_buffers(pa.string(), 1, [None, offsets, pa.py_buffer(data)])
    batch = pa.RecordBatch.from_arrays([invalid], names=["text"])
    monkeypatch.setattr(parquet, "_LARGE_BATCH_BYTES", 0)
    assert parquet._prefix_large_strings(batch) is batch
    with pytest.raises(UnicodeDecodeError):
        batch.to_pylist()


def test_duplicate_field_names_and_small_batch_remain_unchanged(monkeypatch):
    column = pa.array(["a" * 300000])
    duplicate = pa.RecordBatch.from_arrays([column, column], names=["a", "a"])
    monkeypatch.setattr(parquet, "_LARGE_BATCH_BYTES", 0)
    assert parquet._prefix_large_strings(duplicate) is duplicate
    small = pa.RecordBatch.from_pydict({"name": ["one", "two"]})
    assert parquet._prefix_large_strings(small) is small
    ascii_batch = pa.RecordBatch.from_pydict({"name": ["a" * 300000]})
    assert parquet._prefix_large_strings(ascii_batch) is ascii_batch


def test_actual_parquet_mixed_types_default_and_ram_mode_exact(tmp_path, monkeypatch):
    path = tmp_path / "sample.parquet"
    table = pa.table({"text": ["\u4e2d\u6587\U0001f600 " * 10000, None, "hello " * 50000, "end"],
                      "big": pa.array(["a" * 300000, "\U0001f600" * 100000, None, "tail"], type=pa.large_string()),
                      "numeric": [1, 2, None, 4],
                      "binary": [b"abc", None, b"\xff\x00", b"tail"]})
    pq.write_table(table, path, row_group_size=4)
    monkeypatch.setattr(parquet, "_LARGE_BATCH_BYTES", 0)
    for cap in (0, 100, 1000000):
        monkeypatch.setenv("AUTOFIND_STREAM_PARQUET_ROWS", "0")
        with patch.object(parquet, "_prefix_large_strings", lambda batch: batch):
            expected = parquet.extract_parquet(path, cap)
        assert parquet.extract_parquet(path, cap) == expected
        monkeypatch.setenv("AUTOFIND_STREAM_PARQUET_ROWS", "1")
        assert parquet.extract_parquet(path, cap) == expected
