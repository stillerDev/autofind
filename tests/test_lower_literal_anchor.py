"""Exact bounded rare-character nominations for large literal exclusions."""
import random
import re
import weakref
from types import SimpleNamespace
from unicodedata import unidata_version

import pytest

from core import search, store


def _check(text, terms):
    needles = [term.lower() for term in terms]
    expected = any(needle in text.lower() for needle in needles)
    assert search._contains_lower_literal(text, needles) == expected


@pytest.mark.skipif(unidata_version != "15.1.0", reason="verified Unicode version")
def test_unicode_simple_lowercase_mapping_is_nominated_and_expansion_guard_complete():
    expansion = []
    for cp in range(0x110000):
        char = chr(cp)
        lower = char.lower()
        if len(lower) != 1:
            expansion.append(cp)
        elif lower != char:
            assert re.fullmatch(re.escape(lower), char, re.IGNORECASE), (cp, lower)
    assert expansion == [0x130]


def test_unicode_literal_exactness_across_sample_and_context_guards(monkeypatch):
    monkeypatch.setattr(search, "_LOWER_LITERAL_MIN_CHARS", 1)
    cases = [
        ("x" * 8191 + "RePoRt", ["report"]),
        ("x" * 8192 + "\u212aELVIN", ["kelvin"]),
        ("x" * 8192 + "\u0130X", ["i\u0307x"]),
        ("x" * 8191 + "A\u03a3A", ["a\u03c3a", "missing"]),
        ("x" * 8192 + "A\u03a3 ", ["a\u03c2 "]),
        ("x" * 8192 + "\u03c3\u03c2", ["\u03c2"]),
        ("x" * 8192 + "\u0131", ["i"]),
        ("x" * 8192 + "\u017f", ["s"]),
        ("x" * 8192 + "\u041e\u0442\u0447\u0415\u0422 \u6c49\u5b57", ["\u043e\u0442\u0447\u0435\u0442 \u6c49\u5b57"]),
        ("x" * 8192 + "\ud800Z", ["\ud800z"]),
        ("only ascii text", ["\u6c49\u5b57"]),
        ("only ascii text", [""]),
        ("only ascii text", []),
    ]
    for text, terms in cases:
        _check(text, terms)


def test_random_exactness_with_sparse_unicode_and_overlapping_nominations(monkeypatch):
    monkeypatch.setattr(search, "_LOWER_LITERAL_MIN_CHARS", 1)
    rng = random.Random(420)
    alphabet = "abAB34\u00df\u1e9e\u03c3\u03c2\u0131\u017f\u0410\u0430\u6c49\u5b57\U0001f600"
    for _ in range(55):
        body = "".join(rng.choices(alphabet, k=1400))
        text = "x" * 8192 + body
        lo = rng.randrange(len(body) - 5)
        needles = [body[lo:lo + 5], "".join(rng.choices(alphabet, k=8))]
        _check(text, needles)
        _check(text, needles[1:])


def test_dense_sample_and_budget_fallback_never_drop_later_matches(monkeypatch):
    monkeypatch.setattr(search, "_LOWER_LITERAL_MIN_CHARS", 1)
    monkeypatch.setattr(search, "_LOWER_LITERAL_CHECKS", 2)
    _check("x" * 8192 + "a" * 100 + "ab", ["ab"])
    _check("x" * 8192 + "\u03c3" * 100 + "\u03c2", ["\u03c2"])
    # Constant-density absent literal must use canonical lower without
    # wasting the nomination budget; also verify unknown UCD fallback.
    with monkeypatch.context() as m:
        m.setattr(search, "_ascii_case_positions", lambda *args: pytest.fail("dense sample scanned"))
        _check("ab" * 10000, ["aa"])
        m.setattr(search, "unidata_version", "unverified")
        _check("x" * 8192 + "\u212aELVIN", ["kelvin"])


@pytest.mark.parametrize("readonly,sealed,count", [(True, False, 2), (False, False, 512), (True, True, 512)])
def test_canonical_text_predicate_releases_previous_string_and_keeps_order(readonly, sealed, count):
    class TrackedText(str):
        pass

    previous = None
    calls = []

    def texts(ids):
        nonlocal previous
        assert len(ids) == count
        for fid, raw in ((1, "accept"), (2, "reject"), (3, "accept last")):
            if previous is not None:
                assert previous() is None
            value = TrackedText(raw)
            previous = weakref.ref(value)
            yield fid, value
            del value  # only consumer may have kept the yielded object

    def predicate(text):
        calls.append(str(text))
        return text.startswith("accept")

    fake = SimpleNamespace(readonly=readonly, sealed=sealed, iter_file_texts=texts)
    assert list(store.Store.iter_matching_file_ids(fake, list(range(count)), predicate)) == [1, 3]
    assert calls == ["accept", "reject", "accept last"]
    assert previous() is None
