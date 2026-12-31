"""Exact greedy scorer parity across codepoints, boundaries and sparse names."""
import random

from core import nameindex


def reference(needle, hay):
    if not needle:
        return None
    position = hay.find(needle)
    if position != -1:
        score = 120.0
        if position == 0:
            score += 40.0
        elif hay[position - 1] in " ._-(":
            score += 20.0
        return score + 30.0 * (len(needle) / max(len(hay), 1))
    score = 0.0
    index = run = 0
    length = len(needle)
    for offset, ch in enumerate(hay):
        if index < length and ch == needle[index]:
            index += 1
            run += 1
            score += 6.0 + 2.0 * run
            if offset == 0 or hay[offset - 1] in " ._-(":
                score += 8.0
        else:
            run = 0
    if index < length:
        return None
    return max(score - 0.4 * (len(hay) - length), 1.0)


def test_scalar_subsequence_preserves_exact_float_scores():
    cases = [
        ("", ""), ("", "abc"), ("a", ""), ("abc", "abc"),
        ("abc", "z abc"), ("abc", "zabc"), ("abc", "a_b-c"),
        ("abc", "abbbbbc"), ("aab", "a a_b"), ("aa", "a" * 1000),
        ("a" * 300, "a_" * 300), ("ab", "x" * 1000 + "a" + "x" * 1000 + "b"),
        ("\u043e\u0442\u0447", "\u043e_\u0442\u0447\u0435\u0442"),
        ("\U0001f600\u03c3", "\U0001f600_\u03c3"), ("\u0130", "i\u0307"),
    ]
    rng = random.Random(323)
    alphabet = "abcde ._-(\u0430\u0431\u0432\u0433\u03c3\u03c2\U0001f600\u0307"
    for _ in range(5000):
        hay = "".join(rng.choices(alphabet, k=rng.randrange(200)))
        needle = "".join(rng.choices(alphabet, k=rng.randrange(1, 25)))
        cases.append((needle, hay))
        # Also dense positives assembled from the hay's actual characters.
        if hay:
            selected = sorted(rng.sample(range(len(hay)), min(len(hay), rng.randrange(1, 20))))
            cases.append(("".join(hay[i] for i in selected), hay))
    for needle, hay in cases:
        assert nameindex._score(needle, hay) == reference(needle, hay)
