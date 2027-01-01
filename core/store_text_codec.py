"""Deterministic compression format for indexed file text."""

from __future__ import annotations

import hashlib
import struct
import zlib
from itertools import pairwise

# A document's text is compressed in fixed-size character blocks so a snippet
# inflates only the needed ~48 KB block instead of the full document.
TEXT_BLOCK_CHARS = 16384


def pack_text(text: str, *, level: int = 6) -> tuple[bytes, int, int, bytes, bytes]:
    """Return hash, character length, block size, offsets and compressed bytes."""
    # Reuse the UTF-8 bytes for both the content digest and compression. A
    # large Unicode document no longer allocates a second whole-file buffer.
    checksum = hashlib.sha256()
    offsets = [0]
    blocks: list[bytes] = []
    total = 0
    # Compression of an identical UTF-8 block at the same level is exact.
    # Keep only a small document-local cache; unique documents stop probing
    # after 32 misses, and short documents never allocate a cache at all.
    cache: dict[bytes, bytes] | None = (
        {} if type(text) is str and type(level) is int
        and 0 < TEXT_BLOCK_CHARS <= 16384 and len(text) >= 4 * TEXT_BLOCK_CHARS else None
    )
    probes = 0
    reused = False
    for start in range(0, len(text), TEXT_BLOCK_CHARS):
        raw = text[start:start + TEXT_BLOCK_CHARS].encode("utf-8")
        checksum.update(raw)
        block = cache.get(raw) if cache is not None else None
        if block is None:
            block = zlib.compress(raw, level)
            if cache is not None and len(cache) < 16:
                cache[raw] = block
        else:
            reused = True
        if cache is not None and not reused:
            probes += 1
            if probes >= 32:
                cache = None
        blocks.append(block)
        total += len(block)
        offsets.append(total)
    return (
        checksum.digest(),
        len(text),
        TEXT_BLOCK_CHARS,
        # Same native-endian signed int32 layout as the original NumPy array.
        struct.pack(f"={len(offsets)}i", *offsets),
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

def unpack_worker_text(packed: tuple[bytes, int, int, bytes, bytes]) -> str:
    """Strictly restore worker-packed blocks without a global text/cache read."""
    digest, length, block_size, offsets, data = packed
    if length < 0 or block_size != TEXT_BLOCK_CHARS:
        raise ValueError("invalid worker text layout")
    count = (length + block_size - 1) // block_size
    if len(offsets) != 4 * (count + 1):
        raise ValueError("invalid worker text offsets")
    points = struct.unpack(f"={count + 1}i", offsets)
    if points[0] != 0 or points[-1] != len(data):
        raise ValueError("invalid worker text size")
    parts = []
    remaining = length
    check = hashlib.sha256()
    for lo, hi in pairwise(points):
        if not 0 <= lo < hi <= len(data):
            raise ValueError("invalid worker text span")
        chars = min(remaining, block_size)
        decoder = zlib.decompressobj()
        raw = decoder.decompress(data[lo:hi], chars * 4 + 1)
        if (not decoder.eof or decoder.unconsumed_tail or decoder.unused_data
                or len(raw) > chars * 4):
            raise ValueError("invalid worker compressed text")
        text = raw.decode("utf-8")
        if len(text) != chars:
            raise ValueError("invalid worker character count")
        check.update(raw)
        parts.append(text)
        remaining -= chars
    if remaining != 0 or check.digest() != digest:
        raise ValueError("worker text checksum mismatch")
    return "".join(parts)
