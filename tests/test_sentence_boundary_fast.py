"""The optimized prefix scanner preserves all original separator semantics."""
from __future__ import annotations

import random
import re
from unittest.mock import patch

from core import chunker

REFERENCE = re.compile(r"(?<=[.!?…;:。！？；：])\s+|\n{2,}")


def reference_spans(text: str) -> list[tuple[int, int]]:
    spans = []
    def append_trimmed(start: int, end: int) -> None:
        piece = text[start:end]
        stripped = piece.strip()
        if stripped:
            leading = len(piece) - len(piece.lstrip())
            spans.append((start + leading, start + leading + len(stripped)))

    start = 0
    for match in REFERENCE.finditer(text):
        append_trimmed(start, match.start())
        start = match.end()
    append_trimmed(start, len(text))
    return spans


def test_random_unicode_separator_and_chunk_parity():
    rng = random.Random(44)
    alphabet = "abcя中😀.!?…;:。！？；： \n\t\r\v\f    "
    for _ in range(3000):
        text = "".join(rng.choices(alphabet, k=rng.randrange(200)))
        assert list(chunker._sentence_spans(text)) == reference_spans(text)
        size = rng.randrange(1, 80)
        overlap = rng.randrange(size)
        result = chunker.chunk_spans(text, size, overlap)
        with patch.object(chunker, "_sentence_spans", reference_spans):
            assert result == chunker.chunk_spans(text, size, overlap)


def test_long_sparse_and_dense_separator_runs():
    for text in (
        "a word " * 10000,
        "First.\n\n \tSecond！\u2003Third\n\n\n  last" * 1000,
        "a!b?c:\n\n\n\n;\t\n:next" * 1000,
    ):
        assert list(chunker._sentence_spans(text)) == reference_spans(text)
        result = chunker.chunk_spans(text)
        with patch.object(chunker, "_sentence_spans", reference_spans):
            assert result == chunker.chunk_spans(text)


def test_dense_sentence_iterator_does_not_prebuffer_document():
    text = "First. Second! Third? " * 100000
    with patch.object(chunker, "_trim", wraps=chunker._trim) as trim:
        spans = chunker._sentence_spans(text)
        assert trim.call_count == 0
        assert next(spans) == (0, 6)
        assert trim.call_count == 1
        assert next(spans) == (7, 14)
        assert trim.call_count == 2


def test_trim_fast_path_matches_slice_strip_for_unicode_bounds():
    rng = random.Random(2027)
    whitespace = "".join(chr(i) for i in range(0x110000) if chr(i).isspace())
    alphabet = "abc\u0410\u4e2d\U0001f600\ud800\u200b\x00" + whitespace
    for _ in range(3000):
        text = "".join(rng.choices(alphabet, k=rng.randrange(100)))
        start = rng.randrange(len(text) + 1)
        end = rng.randrange(start, len(text) + 1)
        piece = text[start:end]
        stripped = piece.strip()
        if stripped:
            leading = len(piece) - len(piece.lstrip())
            expected = (start + leading, start + leading + len(stripped))
        else:
            expected = (start, start)
        assert chunker._trim(text, start, end) == expected
