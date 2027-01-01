"""Skipping impossible date formats must preserve existing precedence."""
from __future__ import annotations

import random
import re
from datetime import date

import pytest

from core.extract import dates


def reference(text: str) -> str | None:
    head = text[:dates.WINDOW]
    for match in dates.ISO_RE.finditer(head):
        year, month, day = map(int, match.groups())
        if dates._valid(year, month, day):
            return f"{year:04d}-{month:02d}-{day:02d}"
    for match in dates.NUMERIC_RE.finditer(head):
        day, month, year = map(int, match.groups())
        if year < 100:
            year += 1900 if year >= date.today().year % 100 + 20 else 2000
        if dates._valid(year, month, day):
            return f"{year:04d}-{month:02d}-{day:02d}"
    for match in dates.WORD_RE.finditer(head.lower()):
        day, name, year = int(match[1]), match[2], int(match[3])
        month = next((value for key, value in dates.MONTHS if re.match(key, name)), None)
        if month is not None and dates._valid(year, month, day):
            return f"{year:04d}-{month:02d}-{day:02d}"
    return None


@pytest.mark.parametrize(("text", "expected"), [
    ("A punctuation-rich header. No numbers! / - .", None),
    ("seq 12345 words and status", None),
    ("٠٥ March ٢٠٢٥", "2025-03-05"),
    ("０５.０３.２０２５", "2025-03-05"),
    ("15 МАРТА 2025", "2025-03-15"),
    ("01/03/2025 ... 2025-05-04", "2025-05-04"),
    ("2025-99-99 then 01/03/2025", "2025-03-01"),
    ("x" * 4000 + " 2025-01-03", None),
])
def test_necessary_predicates_leave_date_format_semantics(text, expected):
    assert dates.find_doc_date(text) == expected == reference(text)


def test_random_headers_match_unconditional_reference():
    rng = random.Random(72)
    fragments = ["words", " ", "...", "/", "-", "١٢٣", "12345", "2025-01-03", "2025-99-99", "01/03/2025", "30.02.2025", "12 March 2025", "28 февраля 2025", "²³"]
    for _ in range(3000):
        text = " ".join(rng.choices(fragments, k=rng.randrange(20)))
        assert dates.find_doc_date(text) == reference(text)


def test_month_prefix_buckets_match_original_regexes_and_suffix_semantics():
    rng = random.Random(2027)
    names = [name for key, _ in dates.MONTHS for name in (
        ("\u043c\u0430\u0439", "\u043c\u0430\u044f") if key == "\u043c\u0430[\u0439\u044f]" else (key,)
    )]
    names += ["mayonnaise", "marching", "January", "\u043c\u0430\u043c", "\u043c\u0430\u0439\u0441\u043a\u0438\u0439", ""]
    alphabet = "asciiABC\u0410\u0430\u044f\u0451\u4e2d\U0001f6000123"
    names += ["".join(rng.choices(alphabet, k=rng.randrange(20))) for _ in range(5000)]
    for name in names:
        expected = next((value for key, value in dates.MONTHS if re.match(key, name)), None)
        assert dates._word_month(name) == expected
        if name:
            assert dates.find_doc_date(f"12 {name} 2025") == reference(f"12 {name} 2025")
    false_candidates = "12 operation 2024 14 sample 1234 3 database 2025 " * 70
    assert dates.find_doc_date(false_candidates) is None
    assert dates.find_doc_date(false_candidates + " 12 March 2025") == "2025-03-12"


def test_custom_month_table_keeps_general_regex_semantics(monkeypatch):
    monkeypatch.setattr(dates, "MONTHS", (("custom|other", 8), ("other", 9)))
    assert dates._word_month("other") == 8
    assert dates.find_doc_date("12 other 2025") == "2025-08-12"
    assert dates._build_month_prefixes() is None



def test_invalid_first_iso_does_not_hide_later_valid_iso():
    assert dates.find_doc_date("mistyped 2025-02-31; corrected invoice date 2025-03-05") == "2025-03-05"
    assert dates.find_doc_date("bad 2025-99-99 then 2025-03-05 and 2025-04-04") == "2025-03-05"
