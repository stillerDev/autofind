"""Bounded book reads avoid reserving the full cap without changing the prefix."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.extract import fb2, prefix


@pytest.mark.parametrize("size", [0, 100, 65535, 65536, 65537, 150000, 250000])
@pytest.mark.parametrize("cap", [0, 100, 65536, 65537, 200000, 20 * 1024 * 1024, -1])
def test_read_prefix_exact(tmp_path, size, cap):
    path = tmp_path / "book.fb2"
    path.write_bytes((b"0123456789" * ((size + 9) // 10))[:size])
    with path.open("rb") as handle:
        expected = handle.read(cap)
    assert fb2._read_prefix(path, cap) == expected


@pytest.mark.parametrize("hint", [0, 65535, 150000, 500000])
def test_opened_size_is_only_a_hint(tmp_path, hint):
    path = tmp_path / "growing.fb2"
    data = b"abcdef" * 40000
    path.write_bytes(data)
    with patch.object(prefix.os, "fstat", return_value=SimpleNamespace(st_size=hint)):
        assert fb2._read_prefix(path, 200000) == data[:200000]
    with patch.object(prefix.os, "fstat", side_effect=OSError("failed stat")):
        assert fb2._read_prefix(path, 300000) == data


@pytest.mark.parametrize("extract,content", [
    (fb2.extract_fb2, b"\xef\xbb\xbf<FictionBook><body><p>First line</p><p>Caf\xc3\xa9</p><p>bad \xff</p></body></FictionBook>"),
    (fb2.extract_fb2, b"plain fallback \xff text"),
    (fb2.extract_mobi, b"<html><body>Caf\xe9 and content</body></html>"),
    (fb2.extract_mobi, b"plain e-book text that has many spaces"),
    (fb2.extract_mobi, b"\x00\xff\x00"),
])
def test_extractors_preserve_decoding_and_capped_output(tmp_path, extract, content):
    path = tmp_path / "book"
    path.write_bytes(content * 10000)
    for cap in (0, 64, 65536, 65537, 100000, 20 * 1024 * 1024):
        def legacy(path, max_bytes):
            with open(path, "rb") as handle:
                return handle.read(max_bytes)
        with patch.object(fb2, "_read_prefix", legacy):
            expected = extract(path, cap)
        assert extract(path, cap) == expected


def test_short_file_never_requests_full_cap(tmp_path):
    path = tmp_path / "small.fb2"
    path.write_bytes(b"abc")
    requests = []
    class TrackingFile:
        def __enter__(self):
            self.handle = path.open("rb")
            return self
        def __exit__(self, *args):
            self.handle.close()
        def fileno(self):
            return self.handle.fileno()
        def read(self, n):
            requests.append(n)
            return self.handle.read(n)
    with patch.object(prefix, "open", return_value=TrackingFile(), create=True):
        assert fb2._read_prefix(path, 20 * 1024 * 1024) == b"abc"
    assert requests == [65536]
