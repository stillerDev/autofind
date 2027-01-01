"""Parquet files are indexed row by row, with a bounded read budget."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.extract import extract_text
from core.scanner import KIND_BY_EXT


class ParquetTests(unittest.TestCase):
    def test_kind_and_rows(self):
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError:
            self.skipTest("pyarrow not installed")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "people.parquet"
            table = pa.table({"name": ["Alice", "Bob"], "city": ["Rome", "Kyiv"]})
            pq.write_table(table, path)
            self.assertEqual(KIND_BY_EXT[".parquet"], "parquet")
            text = extract_text(str(path), "parquet")
            self.assertIn("name = Alice", text)
            self.assertIn("city = Kyiv", text)

    def test_nested_leaf_columns_are_projected_by_full_path(self):
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError:
            self.skipTest("pyarrow not installed")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested.parquet"
            table = pa.table({
                "person": pa.array([{"name": "Alice", "city": "Rome"}],
                                   type=pa.struct([("name", pa.string()), ("city", pa.string())])),
                "tags": [["invoice", "sample"]],
                "id": [17],
            })
            pq.write_table(table, path)
            for stream in ("0", "1"):
                with self.subTest(stream=stream), \
                     mock.patch.dict("os.environ", {"AUTOFIND_STREAM_PARQUET_ROWS": stream}), \
                     mock.patch("core.extract.parquet._LARGE_BATCH_BYTES", 0):
                    text = extract_text(path, "parquet")
                    self.assertEqual(text,
                                     "person = {'name': 'Alice', 'city': 'Rome'} | tags = ['invoice', 'sample'] | id = 17")
                    # The column cap still counts individual source leaves,
                    # not a whole struct with every nested child.
                    with mock.patch("core.extract.parquet.MAX_COLUMNS", 1):
                        self.assertEqual(extract_text(path, "parquet"), "person = {'name': 'Alice'}")

    def test_missing_pyarrow_is_soft(self):
        with mock.patch.dict("sys.modules", {"pyarrow": None, "pyarrow.parquet": None}):
            text = extract_text("missing.parquet", "parquet")
        self.assertEqual(text, "")


if __name__ == "__main__":
    unittest.main()
