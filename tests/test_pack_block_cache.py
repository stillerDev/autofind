"""Repeated zlib blocks reuse exact bytes inside one document only."""
from __future__ import annotations

import hashlib
import struct
import zlib
from unittest.mock import patch

import pytest

from core import store_text_codec as codec


def _reference(text, level=6):
    offsets = [0]
    blocks = []
    for start in range(0, len(text), codec.TEXT_BLOCK_CHARS):
        block = zlib.compress(text[start:start + codec.TEXT_BLOCK_CHARS].encode(), level)
        blocks.append(block)
        offsets.append(offsets[-1] + len(block))
    return (hashlib.sha256(text.encode()).digest(), len(text), codec.TEXT_BLOCK_CHARS,
            struct.pack(f"={len(offsets)}i", *offsets), b"".join(blocks))


@pytest.mark.parametrize("level", [-1, 0, 1, 4, 6, 9])
def test_repeated_unicode_blocks_identical_and_cache_scoped(level, monkeypatch):
    monkeypatch.setattr(codec, "TEXT_BLOCK_CHARS", 64)
    a = "\u4e2d\U0001f600" * 32
    b = "sample report 1234 abcdefghijklmnop" * 2
    b = b[:64]
    text = (a + b) * 60 + "tail"
    expected = _reference(text, level)
    with patch.object(codec.zlib, "compress", wraps=zlib.compress) as compress:
        assert codec.pack_text(text, level=level) == expected
        assert compress.call_count == 3
        assert codec.pack_text(text, level=level) == expected
        assert compress.call_count == 6
    assert codec.unpack_worker_text(expected) == text


def test_cache_cap_and_miss_cutoff(monkeypatch):
    monkeypatch.setattr(codec, "TEXT_BLOCK_CHARS", 16)
    unique = [f"{i:016x}" for i in range(40)]
    text = "".join(unique) + unique[0] * 40
    expected = _reference(text)
    with patch.object(codec.zlib, "compress", wraps=zlib.compress) as compress:
        assert codec.pack_text(text) == expected
        assert compress.call_count == 80  # no hit in first 32 blocks disables cache
    text = "".join(unique[:16]) + unique[0] * 20 + unique[16] * 20
    expected = _reference(text)
    with patch.object(codec.zlib, "compress", wraps=zlib.compress) as compress:
        assert codec.pack_text(text) == expected
        assert compress.call_count == 36  # the 17th distinct key is not retained


def test_small_and_partial_blocks_preserve_legacy(monkeypatch):
    monkeypatch.setattr(codec, "TEXT_BLOCK_CHARS", 16)
    for text in ("", "a", "x" * 16, "x" * 48, "x" * 63, "x" * 64, "x" * 65):
        assert codec.pack_text(text) == _reference(text)
    with patch.object(codec.zlib, "compress", wraps=zlib.compress) as compress:
        codec.pack_text("x" * 48)
        assert compress.call_count == 3
