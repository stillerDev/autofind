"""Vectorized literal exclusion preserves candidate identity and stable order."""
from unittest.mock import patch

import numpy as np
import pytest

from core import nameindex


@pytest.mark.parametrize("native", ["0", "1"])
def test_subsequence_skip_matches_reference_with_large_sparse_candidates(monkeypatch, native):
    monkeypatch.setenv("AUTOFIND_NATIVE_FUZZY", native)
    names = [f"invoice_project_{i:05d}.txt" for i in range(1400)]
    names += [f"ip_{i:03d}.txt" for i in range(9)]
    names += [f"\u043e\u0442\u0447\u0435\u0442_\u043f\u0440\u043e\u0435\u043a\u0442_{i:05d}.txt" for i in range(700)]
    rows = [
        {"id": i * 17 + 3, "path": f"C:/synthetic/{name}", "name": name,
         "char_mask": nameindex.char_mask(name.lower()), "kind": "text",
         "size": 1, "mtime": i}
        for i, name in enumerate(names)
    ]
    idx = nameindex.NameIndex.from_rows(rows)
    for needle in ("ip", "\u043e\u043f"):
        positions = idx._candidates(needle)
        assert len(positions) >= 256
        for candidates in (positions, positions[:200], positions[::-1]):
            for taken in ({int(candidates[1])},
                          set(map(int, candidates[::17])) | {999999},
                          set(map(int, candidates))):
                kept = np.array([i for i in candidates.tolist() if i not in taken],
                                dtype=candidates.dtype)
                with patch.object(nameindex.NameIndex, "_candidates", return_value=kept):
                    expected = idx._subsequence(needle, 50)
                with patch.object(nameindex.NameIndex, "_candidates", return_value=candidates):
                    assert idx._subsequence(needle, 50, skip=taken) == expected
