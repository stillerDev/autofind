"""Long packed-prefix fallback preserves the original raw-byte scope predicate."""
import numpy as np
import pytest

from core import nameindex


def _legacy(index, prefixes):
    count = len(index)
    mask = np.zeros(count, dtype=bool)
    lengths = index.path_lower_offsets[1:] - index.path_lower_offsets[:-1] - 1
    safe = len(index.path_lower_array) - 1
    for prefix in prefixes:
        encoded = prefix.encode("utf-8", "surrogatepass")
        if not encoded:
            mask[:] = True
            continue
        length = len(encoded)
        ok = lengths >= length
        for offset, byte in enumerate(encoded):
            rows = np.minimum(index.path_lower_offsets[:-1] + offset, safe)
            ok &= index.path_lower_array[rows] == byte
        has_next = lengths > length
        next_byte = np.zeros(count, dtype=np.uint8)
        if has_next.any():
            rows = index.path_lower_offsets[:-1] + length
            next_byte[has_next] = index.path_lower_array[np.minimum(rows[has_next], safe)]
        ok &= (lengths == length) | np.isin(next_byte, [47, 92])
        mask |= ok
    return np.nonzero(mask)[0]


@pytest.mark.parametrize("repeat", [1, 1500])
def test_long_prefix_scan_matches_raw_fallback_bytes(monkeypatch, repeat):
    monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "0")
    paths = [
        "C:/long/path/file.txt", "C:/long/path", "C:/long/pathology/other.txt",
        "C:/else/c:/long/path/file.txt", "C:/long/path\\nested/file.txt",
        "C:/long/path\x00extra/file.txt", "C:/long/path\x00",
        "C:/long/path/c:/long/path/file.txt", "C:/long/path\x00", "C:/long/pa",
        "C:/long/\u039f\u03a3/file.txt", "C:/long/\u0130/file.txt",
        "C:/long/\ud800/file.txt", "C:/long/path2/file.txt", "C:/long/path/\x00",
    ] * repeat
    names = [path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] for path in paths]
    n = len(paths)
    index = nameindex.NameIndex(
        np.arange(n), np.zeros(n, dtype=np.int64), names, [name.lower() for name in names],
        paths, ["text"] * n, np.ones(n, dtype=np.int64), np.ones(n),
    )
    cases = (
        [], [""], ["c:"], ["c:/long"], ["c:/long/path"], ["c:/long/pathology"],
        ["c:/long/path", "c:/long/path2"], ["c:/long/path", "c:/long/path"],
        ["c:/long/path\x00"], ["c:/long/path/\x00"], ["c:/long/\u03bf\u03c2"],
        ["c:/long/i\u0307"], ["c:/long/\ud800"], ["c:/long/missing"],
        ["C:/long/path"], ["c:/long/pa"], ["c:/long/path/file.txt"],
        ["c:/else/c:/long/path", "c:/long/path"], ["" ,"c:/long/path"],
    )
    for prefixes in cases:
        assert np.array_equal(index.scope_positions(prefixes), _legacy(index, prefixes))
    assert index._paths_view is None
