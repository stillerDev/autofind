"""Binary Arrow prefixes preserve Python bytes display, not raw payloads."""
from __future__ import annotations

import random
from unittest.mock import patch

import pytest

from core.extract import parquet

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")


@pytest.mark.parametrize("kind", ["binary", "large_binary"])
@pytest.mark.parametrize("cap", [1, 2, 3, 10, 160, 257])
def test_binary_prefix_quote_escape_null_and_offsets(kind, cap, monkeypatch):
    monkeypatch.setattr(parquet, "MAX_CELL", cap)
    rng = random.Random(69)
    values = [b"unused", None, b"", b"single" * 50000 + b"'", b"double" * 50000 + b'"',
              b"both" * 50000 + b"'" + b'"', b"'" + b"a" * 300000 + b'"',
              b"\x00\xff\t\n\r\\" * 200, bytes(range(256)) * 3, None]
    values.extend(rng.randbytes(rng.randrange(600)) for _ in range(150))
    source = pa.array(values, type=getattr(pa, kind)()).slice(1)
    prefix = parquet._prefix_binary_array(pa, source)
    assert prefix.type == source.type
    assert prefix.null_count == source.null_count
    assert prefix.nbytes < source.nbytes
    assert [None if x is None else str(x)[:cap] for x in prefix.to_pylist()] == [
        None if x is None else str(x)[:cap] for x in source.to_pylist()]


def test_binary_prefix_default_and_ram_mode_exact(tmp_path, monkeypatch):
    path = tmp_path / "sample.parquet"
    table = pa.table({"blob": [b"abc" * 200000 + b"'", None, b"\x00\xff" * 300000 + b'"', b"short"],
                      "label": ["sample", "missing", "invoice", "end"],
                      "fixed": pa.array([b"abc", b"123", None, b"xyz"], type=pa.binary(3))})
    pq.write_table(table, path, row_group_size=4)
    monkeypatch.setattr(parquet, "_LARGE_BATCH_BYTES", 0)
    monkeypatch.setenv("AUTOFIND_PARQUET_BINARY_PREFIX", "1")
    for cap in (0, 100, 1000000):
        monkeypatch.setenv("AUTOFIND_STREAM_PARQUET_ROWS", "0")
        with patch.object(parquet, "_prefix_large_strings", lambda batch: batch):
            expected = parquet.extract_parquet(path, cap)
        assert parquet.extract_parquet(path, cap) == expected
        monkeypatch.setenv("AUTOFIND_STREAM_PARQUET_ROWS", "1")
        assert parquet.extract_parquet(path, cap) == expected


def test_binary_prefix_guard_duplicate_names_and_nonpositive_cap(monkeypatch):
    monkeypatch.setattr(parquet, "_LARGE_BATCH_BYTES", 0)
    column = pa.array([b"a" * 300000])
    duplicate = pa.RecordBatch.from_arrays([column, column], names=["a", "a"])
    assert parquet._prefix_large_strings(duplicate) is duplicate
    normal = pa.RecordBatch.from_arrays([column], names=["a"])
    monkeypatch.delenv("AUTOFIND_PARQUET_BINARY_PREFIX", raising=False)
    assert parquet._prefix_large_strings(normal) is normal
    monkeypatch.setenv("AUTOFIND_PARQUET_BINARY_PREFIX", "1")
    assert parquet._prefix_large_strings(normal).nbytes < normal.nbytes
    monkeypatch.setattr(parquet, "MAX_CELL", 0)
    assert parquet._prefix_large_strings(normal) is normal
