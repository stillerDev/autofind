"""Skipping impossible date formats must preserve existing precedence."""
from __future__ import annotations

import random
import re
from datetime import date

import pytest

from core.extract import dates


def reference(text: str) -> str | None:
    head = text[:dates.WINDOW]
    match = dates.ISO_RE.search(head)
    if match:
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
