"""Large Arrow batches use zero-copy row views with exact pylist semantics."""
from __future__ import annotations

import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import pytest

from core.extract import parquet

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")


def test_actual_arrow_types_multibyte_caps_and_row_order(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.parquet"
    table = pa.table({
        "name": ["\u0421\u0447\u0435\u0442 " * 70, None, "\u6c49\u5b57", "last"],
        "id": [1, 2, None, 4],
        "binary": [b"\x00\xff" * 100, b"example", None, b"last"],
        "decimal": pa.array([Decimal("12.34"), None, Decimal("-0.12"), Decimal("0.00")],
                            type=pa.decimal128(8, 2)),
        "stamp": pa.array([datetime.datetime(2025, 1, 1), None,
                           datetime.datetime(2026, 2, 2), datetime.datetime(2027, 3, 3)]),
        "flag": [True, False, None, True],
    })
    pq.write_table(table, path, row_group_size=2)
    monkeypatch.setattr(parquet, "_LARGE_BATCH_BYTES", 0)
    for row_cap in (0, 1, 3, 200):
        monkeypatch.setattr(parquet, "MAX_ROWS", row_cap)
        for byte_cap in (0, 30, 20000):
            monkeypatch.setenv("AUTOFIND_STREAM_PARQUET_ROWS", "0")
            expected = parquet.extract_parquet(path, byte_cap)
            monkeypatch.setenv("AUTOFIND_STREAM_PARQUET_ROWS", "1")
            assert parquet.extract_parquet(path, byte_cap) == expected
            if row_cap == 200 and byte_cap == 20000:
                assert "decimal = 12.34" in expected
                assert "name = \u6c49\u5b57" in expected
                assert "name = last" in expected
    path.unlink()


def test_large_batch_row_slices_exact_and_late_error_not_hidden(monkeypatch):
    class Batch:
        nbytes = 10 * 1024 * 1024
        num_rows = 5

        def __init__(self, fail):
            self.fail = fail
            self.slices = []

        def to_pylist(self):
            if self.fail:
                raise ValueError("synthetic invalid later Arrow cell")
            return [{"text": f"row {i}"} for i in range(self.num_rows)]

        def slice(self, start, length):
            assert length == 1
            self.slices.append(start)

            def convert():
                if self.fail and start == 4:
                    raise ValueError("synthetic invalid later Arrow cell")
                return [{"text": f"row {start}"}]

            return SimpleNamespace(to_pylist=convert)

    monkeypatch.setattr(parquet, "MAX_ROWS", 2)
    for fail in (False, True):
        for mode in ("0", "1"):
            batch = Batch(fail)
            file = SimpleNamespace(schema=SimpleNamespace(names=["text"], column=lambda _: SimpleNamespace(path="text")),
                                   iter_batches=lambda batch=batch, **kwargs: iter([batch]))
            monkeypatch.setenv("AUTOFIND_STREAM_PARQUET_ROWS", mode)
            with mock.patch.object(pq, "ParquetFile", return_value=file):
                actual = parquet.extract_parquet("synthetic.parquet")
            assert actual == ("" if fail else "text = row 0\ntext = row 1")
            assert batch.slices == (list(range(5)) if mode == "1" else [])


def test_small_batch_retains_original_conversion(monkeypatch):
    batch = SimpleNamespace(nbytes=40, to_pylist=lambda: [{"text": "small"}])
    file = SimpleNamespace(schema=SimpleNamespace(names=["text"], column=lambda _: SimpleNamespace(path="text")),
                           iter_batches=lambda batch=batch, **kwargs: iter([batch]))
    monkeypatch.setenv("AUTOFIND_STREAM_PARQUET_ROWS", "1")
    with mock.patch.object(pq, "ParquetFile", return_value=file):
        assert parquet.extract_parquet("synthetic.parquet") == "text = small"
