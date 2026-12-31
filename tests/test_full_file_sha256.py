"""Full file hashing retains exact digests and custom read-size semantics."""
from __future__ import annotations

import hashlib
from unittest.mock import patch

import pytest

from core.scanner import sha256_file


@pytest.mark.parametrize("size", [0, 1, 257, 262143, 262144, 262145, 1048576, 1048579])
def test_default_full_digest_matches_hashlib(size, tmp_path):
    path = tmp_path / "unicode-\u0434\u0430\u043d\u043d\u044b\u0435-\U0001f600.bin"
    data = (bytes(range(256)) * (size // 256 + 1))[:size]
    path.write_bytes(data)
    expected = hashlib.sha256(data).digest()
    with patch("core.scanner.hashlib.file_digest", wraps=hashlib.file_digest) as fast:
        assert sha256_file(path) == expected
        fast.assert_called_once()
    assert sha256_file(str(path), 1 << 20) == expected


@pytest.mark.parametrize("chunk", [1, 7, 4096, 262144, -1, True])
def test_nondefault_chunks_keep_original_read_semantics(tmp_path, chunk):
    path = tmp_path / "sample"
    data = b"small full content" * 27
    path.write_bytes(data)
    with patch("core.scanner.hashlib.file_digest", side_effect=AssertionError("custom read size")):
        assert sha256_file(path, chunk) == hashlib.sha256(data).digest()


def test_negative_chunk_matches_legacy_read_and_int_subclass_stays_custom(tmp_path):
    path = tmp_path / "sample"
    data = b"some content"
    path.write_bytes(data)
    # BufferedReader rejects sizes below -1 on Python 3.13; preserve the
    # actual interpreter's former behavior rather than normalize the value.
    try:
        with path.open("rb") as f:
            expected = hashlib.sha256(f.read(-3)).digest()
    except ValueError:
        with pytest.raises(ValueError):
            sha256_file(path, -3)
    else:
        assert sha256_file(path, -3) == expected

    class CustomChunk(int):
        pass

    with patch("core.scanner.hashlib.file_digest", side_effect=AssertionError("custom read size")):
        assert sha256_file(path, CustomChunk(1 << 20)) == hashlib.sha256(data).digest()


def test_zero_and_noninteger_chunk_keep_legacy_behavior(tmp_path):
    path = tmp_path / "sample"
    path.write_bytes(b"not empty")
    assert sha256_file(path, 0) == hashlib.sha256(b"").digest()
    assert sha256_file(path, False) == hashlib.sha256(b"").digest()
    with pytest.raises(TypeError):
        sha256_file(path, float(1 << 20))


def test_open_error_and_hash_error_are_not_retried_or_hidden(tmp_path):
    path = tmp_path / "missing"
    with pytest.raises(FileNotFoundError):
        sha256_file(path)
    path.write_bytes(b"some data")
    with patch("core.scanner.hashlib.file_digest", side_effect=OSError("read failure")) as fast:
        with pytest.raises(OSError, match="read failure"):
            sha256_file(path)
        fast.assert_called_once()
