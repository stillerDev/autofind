"""Two-byte literal scans retain regex offsets and exact shortlist/tie order."""
from unittest.mock import patch

import numpy as np

from core import nameindex as n


def test_dense_pairs_match_original_regex_shortlist_at_tile_boundaries():
    names = [f"re-report-\u043e-{i:04d}.txt" for i in range(1500)]
    byte_offset = sum(len(name.encode("utf-8")) + 1 for name in names)
    # First byte of this match is the last start in a tile.
    names.append("x" * (131071 - byte_offset) + "re")
    variants = [
        "repeat-re-re", "xre", "\u043e\u0442\u0447\u0435\u0442", "aa-aa", "xx\x00re",
        "ab-ab", "ba-ba", "re-start", "r\x00e", "\ud800re", "zz", "",
    ]
    names.extend(f"{variants[i % len(variants)]}{i}" for i in range(33000))
    count = len(names)
    index = n.NameIndex(
        np.arange(count, dtype=np.int64), np.zeros(count, dtype=np.int64),
        names, [name.lower() for name in names], names, ["text"] * count,
        np.ones(count, dtype=np.int64), np.arange(count, dtype=np.float64),
    )
    for q in (
        "re", "or", "rt", "ab", "ba", "aa", "zz", "x\x00", "\u043e",
        "rare", "r", "notfound", "\x00e",
    ):
        for limit in (12, 200, count):
            # Below the guard only the original regex path runs. All packed
            # arrays and scores remain those of the same large corpus.
            with patch.object(n.NameIndex, "__len__", return_value=32767):
                expected = index._literal(q, limit)
            assert index._literal(q, limit) == expected
    assert any(position == 1500 for position, _ in index._literal("re", count))
