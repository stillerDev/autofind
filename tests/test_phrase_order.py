"""Quoted phrases keep their word order across all retrieval channels."""

from __future__ import annotations

import unittest

from core.query import understand
from core.search import phrase_words_in_order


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


if __name__ == "__main__":
    unittest.main()
