"""Streaming text compression preserves the existing on-disk bytes exactly."""
from __future__ import annotations

import hashlib
import random
import zlib

import numpy as np
import pytest

from core.store_text_codec import TEXT_BLOCK_CHARS, pack_text, unpack_worker_text


def reference(text: str) -> tuple[bytes, int, int, bytes, bytes]:
    offsets = [0]
    chunks = []
    for i in range(0, len(text), TEXT_BLOCK_CHARS):
        chunk = zlib.compress(text[i:i + TEXT_BLOCK_CHARS].encode("utf-8"), 6)
        chunks.append(chunk)
        offsets.append(offsets[-1] + len(chunk))
    return (hashlib.sha256(text.encode("utf-8")).digest(), len(text), TEXT_BLOCK_CHARS,
            np.asarray(offsets, dtype=np.int32).tobytes(), b"".join(chunks))


@pytest.mark.parametrize("length", [0, 1, 200, TEXT_BLOCK_CHARS - 1, TEXT_BLOCK_CHARS,
                                    TEXT_BLOCK_CHARS + 1, 3 * TEXT_BLOCK_CHARS + 17])
def test_exact_digest_offsets_and_zlib_blocks(length):
    rng = random.Random(42)
    text = "".join(rng.choices("abc \r\nЖ中😀́\x00", k=length))
    packed = pack_text(text)
    assert packed == reference(text)
    assert unpack_worker_text(packed) == text


def test_no_full_document_encoding():
    class BoundedEncoding(str):
        def encode(self, *args, **kwargs):
            raise AssertionError("do not encode the complete document")

    text = BoundedEncoding("sample Ж😀 " * TEXT_BLOCK_CHARS)
    assert pack_text(text) == reference(str(text))
