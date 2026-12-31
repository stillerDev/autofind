"""Bounded TAR member reads preserve exact extraction and byte caps."""
from __future__ import annotations

import io
import tarfile
from unittest.mock import patch

import pytest

from core.extract import archive


@pytest.mark.parametrize("mode,suffix", [("w", ".tar"), ("w:gz", ".tgz"), ("w:bz2", ".tbz2"), ("w:xz", ".txz")])
def test_tar_small_and_large_members_keep_existing_text(tmp_path, mode, suffix):
    path = tmp_path / ("archive" + suffix)
    entries = [
        ("empty.txt", b""), ("notes.txt", b"sample invoice document\n"),
        ("unicode.txt", "\u0410\u0411\u0412 \u4e2d\u6587".encode()),
        ("large.txt", b"x" * archive.MAX_ENTRY_BYTES),
        ("oversized.txt", b"y" * (archive.MAX_ENTRY_BYTES + 1)),
        ("binary.txt", b"\x00bad"), ("image.png", b"not textual"),
    ]
    with tarfile.open(path, mode) as out:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            out.addfile(info, io.BytesIO(data))
    expected = "=== notes.txt ===\nsample invoice document\n\n\n=== unicode.txt ===\n\u0410\u0411\u0412 \u4e2d\u6587\n\n=== large.txt ===\n" + "x" * archive.MAX_ENTRY_BYTES
    assert archive.extract_tar(path, max_bytes=8 * 1024**2) == expected
    # Budgets below the member size must still retain the original labeled,
    # character-budget truncation semantics, not become a raw-byte cap.
    assert archive.extract_tar(path, max_bytes=12) == "=== notes.tx"


def test_tar_member_read_uses_validated_size_not_full_cap(tmp_path):
    path = tmp_path / "tiny.tar"
    with tarfile.open(path, "w") as out:
        for size in (0, 100, 1000, archive.MAX_ENTRY_BYTES):
            info = tarfile.TarInfo(f"size-{size}.txt")
            info.size = size
            out.addfile(info, io.BytesIO(b"x" * size))
    reads = []
    original = tarfile.ExFileObject.read

    def tracked(handle, size=-1):
        reads.append(size)
        return original(handle, size)

    with patch.object(tarfile.ExFileObject, "read", tracked):
        archive.extract_tar(path)
    assert reads == [0, 100, 1000, archive.MAX_ENTRY_BYTES]


@pytest.mark.parametrize("suffix", [".gz", ".bz2", ".xz"])
def test_single_compressed_stream_preserves_capped_prefix_and_concatenation(tmp_path, suffix):
    import bz2
    import gzip
    import lzma

    module = {".gz": gzip, ".bz2": bz2, ".xz": lzma}[suffix]
    path = tmp_path / ("log" + suffix)
    first = ("sample invoice document \u0410\u0411\u0412\n" * 5000).encode()
    second = b"other line end\n" * 150_000
    path.write_bytes(module.compress(first) + module.compress(second))
    for cap in (0, 1, 4096, 65536, 65537, len(first), len(first) + 1,
                archive.MAX_ENTRY_BYTES, archive.MAX_ENTRY_BYTES + 1, -1):
        with module.open(path, "rb") as handle:
            baseline = archive._decode(handle.read(min(cap, archive.MAX_ENTRY_BYTES)))
        expected = f"=== log ===\n{baseline}" if baseline is not None else ""
        assert archive.extract_single(path, max_bytes=cap) == expected


@pytest.mark.parametrize("suffix", [".gz", ".bz2", ".xz"])
def test_single_compressed_short_binary_and_truncated_stream(tmp_path, suffix):
    import bz2
    import gzip
    import lzma

    module = {".gz": gzip, ".bz2": bz2, ".xz": lzma}[suffix]
    path = tmp_path / ("log" + suffix)
    path.write_bytes(module.compress(b"sample invoice document"))
    assert archive.extract_single(path) == "=== log ===\nsample invoice document"
    path.write_bytes(module.compress(b"\x00binary"))
    assert archive.extract_single(path) == ""
    path.write_bytes(module.compress(b"sample invoice document" * 5000)[:-5])
    assert archive.extract_single(path) == ""
