"""Deterministic compression format for indexed file text."""

from __future__ import annotations

import hashlib
import zlib

from .lazynp import np

# A document's text is compressed in fixed-size character blocks so a snippet
# inflates only the needed ~48 KB block instead of the full document.
TEXT_BLOCK_CHARS = 16384


def pack_text(text: str) -> tuple[bytes, int, int, bytes, bytes]:
    """Return hash, character length, block size, offsets and compressed bytes."""
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    offsets = [0]
    blocks: list[bytes] = []
    total = 0
    for start in range(0, len(text), TEXT_BLOCK_CHARS):
        block = zlib.compress(text[start:start + TEXT_BLOCK_CHARS].encode("utf-8"), 6)
        blocks.append(block)
        total += len(block)
        offsets.append(total)
    return (
        digest,
        len(text),
        TEXT_BLOCK_CHARS,
        np.asarray(offsets, dtype=np.int32).tobytes(),
        b"".join(blocks),
    )


def unpack_text(blob: bytes | None) -> str:
    """Decode a legacy single-stream text blob."""
    if not blob:
        return ""
    try:
        return zlib.decompress(blob).decode("utf-8", "replace")
    except zlib.error:
        return ""
