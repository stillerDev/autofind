"""Hot delta opens once and can build from a streamed SQLite cursor."""

from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from core import vectors


@pytest.mark.parametrize("expected_count", [1,3,7])
def test_streamed_delta_count_mismatch(expected_count):
    dim=8
    q=np.arange(dim,dtype=np.float32)
    rows=[{"id":10,"vec":q.tobytes()}, {"id":22,"vec":vectors.quantize_vector(-q)},
          {"id":31,"vec":b"\0"*(dim+3)}]
    expected=vectors.HotLayer.from_rows(rows,dim)
    actual=vectors.HotLayer.from_row_iter(iter(rows),dim,expected_count)
    assert actual is not None
    assert actual.count==expected.count
    np.testing.assert_array_equal(actual.ids,expected.ids)
    np.testing.assert_array_equal(actual.matrix,expected.matrix)
    assert actual.search(q,3)==expected.search(q,3)
    assert vectors.HotLayer.from_row_iter(iter([]),dim,expected_count) is None


def test_hot_open_no_whole_file_read_and_truncated_rejected(tmp_path):
    ids=np.arange(20,dtype=np.int64)
    matrix=np.arange(20*384,dtype=np.float32).reshape(20,384)
    layer=vectors.HotLayer(ids,matrix,384)
    path=tmp_path/"delta.hot"
    assert layer.save(path)
    with patch.object(Path,"read_bytes",side_effect=AssertionError("full file read")):
        opened=vectors.HotLayer.open(path,384)
    assert opened is not None
    np.testing.assert_array_equal(opened.ids, layer.ids)
    np.testing.assert_array_equal(opened.matrix, layer.matrix)
    assert opened.search(matrix[0],5)==layer.search(matrix[0],5)
    with path.open("r+b") as handle:
        handle.truncate(path.stat().st_size-1)
    assert vectors.HotLayer.open(path,384) is None
