"""Known-term correction suppression must use only the original vocabulary window."""

import difflib
import random
from collections import Counter
from types import SimpleNamespace
from unittest.mock import patch

from core.store import Store


def _scan(words, term):
    class Connection:
        def execute(self, sql, args):
            assert "LIMIT 4000" in sql
            assert args == (term[:2], term[:2] + "\U0010ffff")
            return SimpleNamespace(fetchall=lambda: [{"term": word} for word in words[:4000]])

    return Store._scan_correction(SimpleNamespace(conn=Connection()), term)


def _original(words, term):
    rows = words[:4000]
    best = None
    counts = Counter(term)
    for candidate in rows:
        if candidate == term:
            return None, len(rows)
        if abs(len(candidate) - len(term)) > 2 or not candidate.isalpha():
            continue
        shared = sum(min(count, candidate.count(char)) for char, count in counts.items())
        upper = 2.0 * shared / (len(term) + len(candidate))
        if upper < 0.8 or (best is not None and upper <= best[0]):
            continue
        ratio = difflib.SequenceMatcher(None, term, candidate).ratio()
        if ratio >= 0.8 and (best is None or ratio > best[0]):
            best = (ratio, candidate)
    return (best[1] if best else None), len(rows)


def test_late_exact_term_avoids_preceding_expensive_scoring():
    words = ["invocie", "invoicex"] + ["invzzzz"] * 3997 + ["invoice"]
    with patch.object(difflib, "SequenceMatcher", side_effect=AssertionError("known term must not score")):
        assert _scan(words, "invoice") == (None, 4000)
    # A term beyond the exact old prefix window is not a known term here.
    outside = ["invocie", "invoicex"] + ["invzzzz"] * 3998 + ["invoice"]
    assert _scan(outside, "invoice") == _original(outside, "invoice")
    assert _scan(outside, "invoice")[0] is not None


def test_known_precheck_preserves_original_typo_and_tie_choices():
    rng = random.Random(127)
    for _ in range(120):
        term = rng.choice(["invoice", "project", "отчет", "unique1", "invest"])
        prefix = term[:2]
        words = [
            prefix + "".join(rng.choices("abcdefghijklmnopqrstuvwxyzабвгд123", k=rng.randrange(2, 10)))
            for _ in range(rng.choice([0, 20, 127, 128, 300, 4000]))
        ]
        if rng.random() < 0.7:
            words.insert(rng.randrange(len(words) + 1), term)
        assert _scan(words, term) == _original(words, term)
