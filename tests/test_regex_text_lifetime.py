"""Regex-only predicates do not allocate unused lowercased documents."""
import weakref
from types import SimpleNamespace

from core import search
from core.query import ParsedQuery


def test_pure_regex_uses_original_text_without_lowering():
    class OriginalCaseOnly(str):
        def lower(self):
            raise AssertionError("regex-only predicate made an unused lowercase copy")

    case_sensitive = search._text_filter(ParsedQuery(not_regexes=["secret"]))
    assert case_sensitive is not None
    assert case_sensitive(OriginalCaseOnly("SECRET"), "")
    assert not case_sensitive(OriginalCaseOnly("secret"), "")
    insensitive = search._text_filter(ParsedQuery(not_regexes=["(?i)secret"]))
    assert insensitive is not None
    assert not insensitive(OriginalCaseOnly("SECRET"), "")
    assert insensitive(OriginalCaseOnly("other"), "secret path handled separately")
    assert search._text_filter(ParsedQuery(not_regexes=["(a+)+$"])) is None


def test_mixed_regex_and_literal_predicate_keeps_existing_case_rules():
    predicate = search._text_filter(ParsedQuery(not_regexes=["secret"], not_contents=["invoice"]))
    assert predicate is not None
    assert predicate("SECRET only", "")
    assert not predicate("secret only", "")
    assert not predicate("INVOICE", "")
    assert predicate("unrelated", "")


def test_path_text_verification_releases_previous_document_and_preserves_id_order():
    class TrackedText(str):
        pass

    previous = None
    calls = []

    def texts(ids):
        nonlocal previous
        for fid, raw in zip(ids, ("alpha", "beta", "gamma")):
            if previous is not None:
                assert previous() is None
            value = TrackedText(raw)
            previous = weakref.ref(value)
            yield fid, value
            del value

    def predicate(fid, text):
        calls.append((fid, str(text)))
        return fid != 4

    fake = SimpleNamespace(iter_file_texts=texts)
    assert list(search._verify_path_texts(fake, [9, 4, 7], predicate)) == [9, 7]
    assert calls == [(9, "alpha"), (4, "beta"), (7, "gamma")]
    assert previous() is None
