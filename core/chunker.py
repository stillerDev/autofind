"""Sentence-aware chunking.

Chunks are sized in characters, tuned to land inside the 300-500 token window
the plan asks for (Russian averages ~3 characters per token). Splitting prefers
sentence ends, then word boundaries, so a chunk never starts mid-word.

Since schema v9 the text is stored **once per file** and a chunk is only a span
into it, so `chunk_spans()` is the primitive: `(start, end)` pairs into the
normalised text. `chunk_text()` stays as the string-shaped wrapper the older
callers and tests use.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

# ASCII and CJK sentence stops: the same boundary rule has to split Chinese and
# Japanese prose (。！？；：) as well as English/Russian (.!?…;:).
SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?…;:。！？；：])\s+|\n{2,}")
# Consume one leading candidate so the regex engine can skip non-delimiter
# characters in C instead of testing a zero-width lookbehind at every offset.
# We restore the original punctuation boundary when constructing each span.
_SENTENCE_RUN = re.compile(r"[.!?…;:。！？；：\n](?:(?<!\n)\s+|(?<=\n)\n+)")

# Both entry points used to repeat the same two literals and could drift apart.
CHUNK_CHARS = 1200
OVERLAP = 200


def normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def chunk_spans(
    text: str, chunk_chars: int = CHUNK_CHARS, overlap: int = OVERLAP
) -> list[tuple[int, int]]:
    """Half-open spans into the *normalised* text, one per chunk.

    The spans are real regions of the source: `text[start:end]` is the chunk,
    with the original line breaks and spacing intact. Overlap is expressed by
    starting the next span a little before the previous one ended when it fits
    within the chunk budget, which is the
    same window `_tail` used to prepend — only now it is a slice, not a copy.
    """
    text = normalize(text)
    if not text:
        return []
    if len(text) <= chunk_chars:
        return [(0, len(text))]

    spans: list[tuple[int, int]] = []
    buf_start: int | None = None
    buf_end = 0
    length = 0

    for s_start, s_end in _sentence_spans(text):
        if s_end - s_start > chunk_chars:
            if buf_start is not None:
                spans.append((buf_start, buf_end))
                buf_start, length = None, 0
            spans.extend(_hard_split_spans(text, s_start, s_end, chunk_chars, overlap))
            continue
        if buf_start is not None and (
            length + (s_end - s_start) + 1 > chunk_chars
            or s_end - buf_start > chunk_chars
        ):
            spans.append((buf_start, buf_end))
            tail = _tail_start(text, buf_end, overlap)
            # Real spans include all separator characters. A wide gap or a
            # near-limit next sentence can make even an overlap alone exceed
            # the chunk budget; discard that optional tail, not new content.
            if tail is None or s_end - tail > chunk_chars:
                buf_start, length = None, 0
            else:
                buf_start = tail  # buf_end stays put: the overlap tail reuses it
                length = buf_end - buf_start
        if buf_start is None:
            buf_start, buf_end = s_start, s_end
        else:
            buf_end = s_end
        length += (s_end - s_start) + 1

    if buf_start is not None:
        spans.append((buf_start, buf_end))
    return [(start, end) for start, end in spans if end > start]


def chunk_text(
    text: str, chunk_chars: int = CHUNK_CHARS, overlap: int = OVERLAP
) -> list[str]:
    normalised = normalize(text)
    return [
        normalised[start:end]
        for start, end in chunk_spans(normalised, chunk_chars, overlap)
    ]


def _sentence_spans(text: str) -> Iterator[tuple[int, int]]:
    """Stream trimmed spans; do not retain one tuple per sentence in a document."""
    position = 0
    for match in _SENTENCE_RUN.finditer(text):
        start = match.start()
        if text[start] != "\n":
            start += 1
        lo, hi = _trim(text, position, start)
        if hi > lo:
            yield lo, hi
        position = match.end()
    lo, hi = _trim(text, position, len(text))
    if hi > lo:
        yield lo, hi


def _hard_split_spans(
    text: str, start: int, end: int, chunk_chars: int, overlap: int
) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    position = start
    while position < end:
        stop = min(position + chunk_chars, end)
        if stop < end:
            pivot = text.rfind(" ", position + chunk_chars // 2, stop)
            if pivot != -1:
                stop = pivot
        trimmed_start, trimmed_end = _trim(text, position, stop)
        if trimmed_end > trimmed_start:
            spans.append((trimmed_start, trimmed_end))
        if stop >= end:
            break
        position = max(stop - overlap, position + 1)
    return spans


def _trim(text: str, start: int, end: int) -> tuple[int, int]:
    # Sentence separators already consume most surrounding whitespace. Avoid
    # allocating and stripping a slice when both boundaries are non-space.
    if start < end and not text[start].isspace() and not text[end - 1].isspace():
        return start, end
    piece = text[start:end]
    stripped = piece.strip()
    if not stripped:
        return start, start
    leading = len(piece) - len(piece.lstrip())
    return start + leading, start + leading + len(stripped)


def _tail_start(text: str, end: int, overlap: int) -> int | None:
    """Where the overlap tail of the previous chunk begins, or None for no tail.

    Mirrors `_tail`: the last `overlap` characters, cut after the first space so
    the next chunk does not start mid-word.
    """
    if overlap <= 0 or end <= overlap:
        return None
    start = end - overlap
    space = text.find(" ", start, end)
    return space + 1 if space != -1 else start
