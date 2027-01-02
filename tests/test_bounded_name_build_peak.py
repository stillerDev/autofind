"""Small alpha tiles and immutable stream buffers preserve all name columns."""
from __future__ import annotations

import random

import numpy as np

from core import nameindex
from tests.test_bounded_name_memory import rows_for
from tests.test_nameindex_memory import check_parity


def test_small_tiles_and_blob_freeze_exact(monkeypatch, tmp_path):
    rng = random.Random(37)
    names = ["".join(rng.choices(" abcXYZ-_0123\u0411\u0130\u6c49\U0001f600", k=rng.randrange(100, 400)))
             for _ in range(2200)]
    rows = rows_for(names, [i // 3 for i in range(len(names))])
    monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_BUILD_PEAK", "0")
    expected = nameindex.NameIndex.from_row_iter(iter(rows))
    assert len(expected.blob_array) > 512 * 1024
    monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_BUILD_PEAK", "1")
    actual = nameindex.NameIndex.from_row_iter(iter(rows))
    check_parity(expected, actual)
    for key in ("blob_array", "name_blob_array", "path_blob_array", "path_lower_array"):
        a, b = getattr(expected, key), getattr(actual, key)
        np.testing.assert_array_equal(a, b)
        assert not b.flags.writeable
    for q in ("\u0411", "\u0130", "abc", "x-z", "alpha beta", "\u6c49", "notpresent"):
        assert expected.search(q, 45) == actual.search(q, 45)
    assert list(expected.name_order) == list(actual.name_order)
    assert list(expected.newest_order) == list(actual.newest_order)
    assert expected.scope_positions(["c:\\"]).tolist() == actual.scope_positions(["c:\\"]).tolist()
    stamps = (len(rows), len(rows), 1.0, 1.0, 1)
    expected.save_sidecar(tmp_path / "baseline.nameidx", stamps)
    actual.save_sidecar(tmp_path / "candidate.nameidx", stamps)
    baselines = list(tmp_path.glob("baseline.nameidx.*.bin"))
    candidates = list(tmp_path.glob("candidate.nameidx.*.bin"))
    assert len(baselines) == len(candidates) == 1
    assert baselines[0].read_bytes() == candidates[0].read_bytes()
