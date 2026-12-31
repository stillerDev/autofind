"""The optimized prefix scanner preserves all original separator semantics."""
from __future__ import annotations

import random
import re
from unittest.mock import patch

from core import chunker

REFERENCE = re.compile(r"(?<=[.!?…;:。！？；：])\s+|\n{2,}")


def reference_spans(text: str) -> list[tuple[int, int]]:
    spans = []
    start = 0
    for match in REFERENCE.finditer(text):
        chunker._append_trimmed(spans, text, start, match.start())
        start = match.end()
    chunker._append_trimmed(spans, text, start, len(text))
    return spans


def test_random_unicode_separator_and_chunk_parity():
    rng = random.Random(44)
    alphabet = "abcя中😀.!?…;:。！？；： \n\t\r\v\f    "
    for _ in range(3000):
        text = "".join(rng.choices(alphabet, k=rng.randrange(200)))
        assert chunker._sentence_spans(text) == reference_spans(text)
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
        assert chunker._sentence_spans(text) == reference_spans(text)
        result = chunker.chunk_spans(text)
        with patch.object(chunker, "_sentence_spans", reference_spans):
            assert result == chunker.chunk_spans(text)
