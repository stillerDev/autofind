"""Length and multiset bounds preserve the exact legacy suggestion scorer."""
import difflib
import random

from core import search


def _oracle(query, rows):
    terms = [token.lower() for token in search.TOKEN_RE.findall(query)
             if len(token) >= 4 and not search.CJK_RE.search(token)]
    best = None
    seen = set()
    for i, row in enumerate(rows.values()):
        if i >= 30:
            break
        for word in search.TOKEN_RE.findall(row["text"].lower()):
            if word in seen:
                continue
            seen.add(word)
            if len(word) < 4 or search.CJK_RE.search(word):
                continue
            for term in terms:
                if word == term:
                    continue
                ratio = difflib.SequenceMatcher(None, term, word).ratio()
                if ratio >= 0.78 and (best is None or ratio > best[0]):
                    best = (ratio, word)
    return best[1] if best else None


def test_suggestion_bounds_preserve_ties_unicode_and_autojunk():
    rng = random.Random(44)
    alphabet = "abcdefg\u0430\u0431\u0432\u0433\u00df\u03a3\u03c2\u0130"
    cases = [
        ("invoce", {1: {"text": "invoace invoice invoce"}, 2: {"text": "invoice"}}),
        ("invocie projcet", {1: {"text": "invoice project project invoice"}}),
        ("\u043e\u0442\u0447\u0435\u0442", {1: {"text": "\u043e\u0442\u0447\u0435\u0442\u044b \u043e\u0442\u0447\u0435\u0442\u0430"}}),
        ("a" * 250 + "bc", {1: {"text": "a" * 250 + "cb " + "a" * 249 + "bc"}}),
        ("abcd", {1: {"text": "abcd abce abcf abcde abcdabc abc"}}),
        ("abc", {1: {"text": "abcdef"}}),
    ]
    for _ in range(120):
        words = ["".join(rng.choices(alphabet, k=rng.randrange(1, 25)))
                 for _ in range(100)]
        query = " ".join(words[rng.randrange(len(words))][::-1] for _ in range(rng.randrange(1, 4)))
        rows = {i: {"text": " ".join(words[i:i + 20])} for i in range(0, len(words), 20)}
        cases.append((query, rows))
    try:
        for query, rows in cases:
            search._SUGGEST_CACHE.clear()
            assert search._suggest_term(query, rows) == _oracle(query, rows)
    finally:
        search._SUGGEST_CACHE.clear()


def test_candidate_cap_and_existing_cache_are_unchanged():
    query = "invoce"
    rows = {i: {"text": "not relevant enough"} for i in range(30)}
    rows[30] = {"text": "invoice"}
    try:
        search._SUGGEST_CACHE.clear()
        assert search._suggest_term(query, rows) is None
        assert query in search._SUGGEST_CACHE
        assert search._suggest_term(query, {1: {"text": "invoice"}}) is None
    finally:
        search._SUGGEST_CACHE.clear()
