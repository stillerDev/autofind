"""Narrow first listing sort matches existing global order and avoids its build."""
import numpy as np
import pytest

from core import nameindex, search


def _index():
    paths = [
        "C:/a/Report.txt", "C:/A/report.txt", "C:/b/\u039f\u03a3.txt",
        "C:/b/\u0130.txt", "C:/folder/\ud800.txt", "C:/a/report.txt",
        "C:/a/report.txt", "C:/a/ends\x00",
    ] * 32 + [f"C:/folder/ordinary-{i}.txt" for i in range(9000)]
    names = [p.rsplit("/", 1)[-1] for p in paths]
    return nameindex.NameIndex(
        np.arange(len(paths)), np.zeros(len(paths), dtype=np.int64),
        names, [name.lower() for name in names], paths, ["text"] * len(paths),
        np.ones(len(paths), dtype=np.int64),
        np.asarray([float(i % 7) for i in range(len(paths))]),
    )


@pytest.mark.parametrize("bounded", ["0", "1"])
@pytest.mark.parametrize("sort", ["name", "newest"])
def test_scoped_order_matches_global_stable_ties_and_memory_mode(monkeypatch, bounded, sort):
    monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", bounded)
    index = _index()
    positions = np.arange(256)
    expected_order = list(index.name_order if sort == "name" else index.newest_order)
    expected = [i for i in expected_order if i < 256]
    if sort == "name":
        index._name_order = None
    else:
        index._newest_order = None
        index._newest_times = None
    index._paths_view = None
    index._names_view = None
    for keep in (1, 7, 100, 256, 1000):
        assert search._cold_scoped_order(index, positions, sort, keep) == expected[:keep]
        assert index._paths_view is None
        assert index._names_view is None
        assert (index._name_order if sort == "name" else index._newest_order) is None
    # Broad requests keep the normal sorted index; once built, later narrow
    # requests use it as well rather than repeating a local sort.
    assert search._cold_scoped_order(index, np.arange(len(index)), sort, 20) is None
    _ = index.name_order if sort == "name" else index.newest_order
    assert search._cold_scoped_order(index, positions, sort, 20) is None


def test_newest_nan_falls_back_to_canonical_global_order():
    index = _index()
    index.mtimes[-1] = float("nan")
    assert search._cold_scoped_order(index, np.arange(10), "newest", 20) is None
