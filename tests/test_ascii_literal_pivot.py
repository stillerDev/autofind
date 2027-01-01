"""Indexed ASCII literal nomination exactly matches the original regex tier."""
from unittest.mock import patch

import numpy as np

from core import nameindex as n


def test_literal_pivot_preserves_first_occurrences_and_shortlist_ties():
    variants = [
        "invoice-report", "report-invoice", "ababa", "babababa", "abc", "ab", "a",
        "\u043e\u0442\u0447\u0435\u0442-invoice", "\ud800report", "x\x00invoice",
        "invoice-invoice", "ababa-aba", "_report", "catalog", "", "000", "aaaa",
        "a b", "txt", "last-report", "rep", "report-final", "invoice project",
    ]
    names = [f"{variants[i % len(variants)]}{i % 7}" for i in range(33000)]
    count = len(names)
    index = n.NameIndex(
        np.arange(count, dtype=np.int64), np.zeros(count, dtype=np.int64),
        names, [name.lower() for name in names], names, ["text"] * count,
        np.ones(count, dtype=np.int64), np.arange(count, dtype=np.float64),
    )
    for needle in (
        "invoice", "report", "aba", "bab", "ababa", "abc", "catalog", "txt",
        "missingzz", "last-report", "invoice project", "000", "aaaa",
        "\u043e\u0442\u0447\u0435\u0442", "in", "x\x00invoice", "this-is-a-very-long-needle",
    ):
        for limit in (12, 200, count):
            with patch.object(n.NameIndex, "_ascii_literal_starts", return_value=None):
                expected = index._literal(needle, limit)
            assert index._literal(needle, limit) == expected
    assert index._ascii_literal_starts("invoice", b"invoice") is not None
    assert index._ascii_literal_starts("missingzz", b"missingzz").size == 0
    for needle in ("000", "aaaa", "invoice project", "\u043e\u0442\u0447\u0435\u0442", "in"):
        assert index._ascii_literal_starts(needle, needle.encode("utf-8")) is None
