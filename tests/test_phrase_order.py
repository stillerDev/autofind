"""Quoted phrases keep their word order across all retrieval channels."""

from __future__ import annotations

import random
import unittest

from core.query import understand
from core.search import TOKEN_RE, phrase_words_in_order


class PhraseOrderTests(unittest.TestCase):
    def test_words_must_follow_the_query_order(self):
        text = "alpha beta gamma delta"
        self.assertTrue(phrase_words_in_order(text, "alpha beta"))
        self.assertTrue(phrase_words_in_order(text, "alpha gamma"))
        self.assertFalse(phrase_words_in_order(text, "gamma alpha"))
        self.assertFalse(phrase_words_in_order(text, "delta beta"))

    def test_short_words_are_ignored(self):
        self.assertTrue(phrase_words_in_order("to be or not to be", "to be"))

    def test_parser_marks_the_phrase(self):
        parsed = understand('"alpha beta"')
        phrases = [term.text for term in parsed.terms if term.phrase]
        self.assertEqual(phrases, ["alpha beta"])


def _token_scan_oracle(haystack, phrase):
    words = TOKEN_RE.findall(phrase.lower())
    if not words:
        return True
    remaining = iter(words)
    expected = next(remaining)
    for match in TOKEN_RE.finditer(haystack.lower()):
        if match.group().startswith(expected):
            expected = next(remaining, None)
            if expected is None:
                return True
    return False


def test_ordered_prefix_skip_and_dense_fallback_match_oracle():
    rng = random.Random(44)
    parts = ["a", "b", "aA", "a_", "xxx", "alpha", "ALPHA", "beta", "_", " ",
             "\n", "-", "0", "\u2163", "\u00b2", "\u0130", "\u039f\u03a3",
             "\u03c2", "\u00df", "\U00010400", "\u0416", "\u754c", "\u3042",
             "\u0301", "\x00", "\ud800"]
    for _ in range(5000):
        haystack = "".join(rng.choices(parts, k=rng.randrange(100)))
        phrase = " ".join(rng.choices(parts, k=rng.randrange(1, 8)))
        assert phrase_words_in_order(haystack, phrase) == _token_scan_oracle(haystack, phrase)
    for haystack, phrase in (
        ("xinvoice " * 5000 + "payment order", "invoice order"),
        ("xinvoice " * 5000 + "invoice payment order", "invoice order"),
        ("invoice " * 5000 + "xorder " * 5000, "invoice order"),
        ("a" * 100000 + " z", "a a"),
        ("alpha_beta alpha-better", "alpha bet alpha bet"),
        ("\u039f\u03a3_\u039f\u03a3", "\u03bf\u03c2 \u03bf\u03c2"),
    ):
        assert phrase_words_in_order(haystack, phrase) == _token_scan_oracle(haystack, phrase)


if __name__ == "__main__":
    unittest.main()
