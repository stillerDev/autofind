"""Text normalization and chunk construction shared by index workers."""

from __future__ import annotations

from dataclasses import dataclass

from .chunker import chunk_spans, normalize


@dataclass(slots=True)
class ChunkedContent:
    text: str
    spans: list[tuple[int, int]]
    chunks: list[str]


def chunk_text(text: str, chunk_chars: int, chunk_overlap: int) -> ChunkedContent:
    """Normalize text and materialize chunks at the existing configured spans."""
    normalized = normalize(text)
    spans = chunk_spans(normalized, chunk_chars, chunk_overlap)
    chunks = [normalized[start:end] for start, end in spans]
    return ChunkedContent(normalized, spans, chunks)
