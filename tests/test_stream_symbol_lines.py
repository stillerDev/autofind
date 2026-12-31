"""Bounded symbol extraction must preserve exact Unicode splitlines semantics."""
from __future__ import annotations

import random
from unittest.mock import patch

from core import symbols


def test_bounded_lines_matches_python_splitlines_at_every_boundary():
    rng = random.Random(44)
    alphabet = "abc \r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029\x00\U0001f600"
    cases = ["", "\r\n", "\n\r", "\r\n\r\n", "x" * 1000,
             "x" * 500 + "\r\n" + "y" * 500, "x" * 500 + "\u2028"]
    cases.extend("".join(rng.choices(alphabet, k=rng.randrange(200))) for _ in range(1200))
    for text in cases:
        for window in (1, 2, 5, 13, 64):
            assert list(symbols._bounded_source_lines(text, window)) == text.splitlines()


def test_symbol_rows_exact_for_mixed_line_endings_and_context():
    text = (
        "# comment\r\ndef alpha():\n    pass\rclass Beta(Parent):\v"
        "  async def gamma():\f\x1c# ignored\x1ddef delta():\x1e"
        "class Epsilon:\x85def zeta():\u2028def eta():\u2029"
        + "x" * 800 + "\r\ndef theta():\n"
    )
    expected = symbols.extract(text, "python")
    with patch.object(symbols, "_SOURCE_STREAM_THRESHOLD", 0):
        with patch.object(symbols, "_bounded_source_lines", side_effect=lambda t: bounded(t, 7)):
            actual = symbols.extract(text, "python")
    assert actual == expected
    assert {item.name for item in actual} == {"alpha", "Beta", "gamma", "delta", "Epsilon", "zeta", "eta", "theta"}
    assert actual[-1].line == expected[-1].line


# Keep the original iterator while mocking its call's window in the test.
bounded = symbols._bounded_source_lines


def test_full_symbol_limit_does_not_consume_later_windows():
    def first_then_fail(_text):
        yield "def first():"
        yield "def second():"
        raise AssertionError("symbol cap must stop iteration")

    with patch.object(symbols, "_SOURCE_STREAM_THRESHOLD", 0):
        with patch.object(symbols, "_bounded_source_lines", side_effect=first_then_fail):
            rows = symbols.extract("large", "python", limit=2)
    assert [(row.name, row.line) for row in rows] == [("first", 1), ("second", 2)]
