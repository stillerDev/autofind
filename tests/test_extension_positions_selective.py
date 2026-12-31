"""Selective large-corpus suffix filtering is byte-for-byte legacy compatible."""
import numpy as np
import pytest

from core import nameindex


def _legacy(index, extensions):
    count = len(index)
    lengths = index.offsets[1:] - index.offsets[:-1] - 1
    ends = index.offsets[1:] - 1
    found = np.zeros(count, dtype=bool)
    safe = len(index.blob_array) - 1
    for extension in extensions:
        encoded = extension.lower().encode("utf-8", "surrogatepass")
        if not encoded:
            continue
        matched = lengths >= len(encoded)
        for offset, byte in enumerate(encoded):
            positions = np.minimum(np.maximum(ends - len(encoded) + offset, 0), safe)
            matched &= index.blob_array[positions] == byte
        found |= matched
    return np.nonzero(found)[0]


@pytest.mark.parametrize("repeat", [1, 2000])
def test_selective_extension_positions_match_legacy_bytes(repeat):
    names = [
        "a.TXT", "b.txt", "report.PDF", "script.py", "script.pyi", "a.tar.gz",
        "a", "", ".", "ends.txt\x00", "embedded\x00.jpg", "x\u0130.txt",
        "x.\u039f\u03a3", "x.\u0442\u0435\u0441\u0442", "x.\ud800",
        "file.js", "file.mjs", "file.cjs", "file.jsx", "x.txt.txt",
    ] * repeat
    n = len(names)
    index = nameindex.NameIndex(
        np.arange(n), np.zeros(n, dtype=np.int64), names, [name.lower() for name in names],
        [f"C:/folder/{name}" for name in names], ["text"] * n,
        np.ones(n, dtype=np.int64), np.ones(n),
    )
    cases = (
        [], [""], [".TXT"], [".pdf"], [".tar.gz"], [".gz"], [".missing"],
        [".js", ".mjs", ".cjs", ".jsx"], [".py", ".pyi"], [".txt", ".pdf"],
        [".\u03bf\u03c2"], [".\u0442\u0435\u0441\u0442"], [".\ud800"],
        ["\x00"], [".txt\x00"], ["."], ["a"], [".txt", ".txt"],
        [".not-even-close-to-a-real-long-suffix"], ["\ud800", ".txt"],
    )
    for extensions in cases:
        assert np.array_equal(index.extension_positions(extensions), _legacy(index, extensions))
    assert index._paths_view is None
    assert index._names_view is None
