import io
import struct

import numpy as np
import pytest

from core import bm25, vault


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("noncontiguous", [False, True])
@pytest.mark.parametrize("seg_postings", [17, 100000])
def test_sealed_writer_keeps_exact_plaintext_segments_and_rankings(tmp_path, monkeypatch, compressed, noncontiguous, seg_postings):
    zstd = bm25._zstd
    if compressed and zstd is None:
        pytest.skip("optional zstandard not installed")
    if not compressed:
        monkeypatch.setattr(bm25, "_zstd", None)
    rows = [(i + 1, "common " * (1 + i % 4) + ("shift_carry " if i % 3 else "shifted ")) for i in range(95)]
    index = bm25.InRamBM25.build(rows)
    index.fingerprint = (95, 95, 2)
    if noncontiguous:
        for field in ("flat_pos", "flat_tfs"):
            source = getattr(index, field)
            holder = np.zeros(len(source)*2, dtype=source.dtype)
            view = holder[::2]
            view[:] = source
            assert not view.flags.c_contiguous
            setattr(index, field, view)
    # Reference bytes are precisely the old full-copy writer slices.
    positions = np.ascontiguousarray(index.flat_pos).tobytes()
    frequencies = np.ascontiguousarray(index.flat_tfs).tobytes()
    key = vault.Vault(b"r" * 32)
    path = tmp_path / "index.bm25seal"
    bm25.write_sealed_segments(path, index, key, seg_postings=seg_postings)
    with path.open("rb") as handle:
        assert handle.read(len(bm25.SEG_MAGIC)) == bm25.SEG_MAGIC
        sealed_header = handle.read(struct.unpack("<Q", handle.read(8))[0])
        assert sealed_header.startswith(vault.MAGIC)
        header = key.open_bytes(sealed_header)
        if compressed:
            header = zstd.ZstdDecompressor().decompress(header)
        with np.load(io.BytesIO(header)) as arrays:
            spans = arrays["seg_postings"].tolist()
            lengths = arrays["seg_sealed"].tolist()
            np.testing.assert_array_equal(arrays["fingerprint"], index.fingerprint)
        offset = 0
        for count, length in zip(spans, lengths):
            assert struct.unpack("<Q", handle.read(8))[0] == length
            sealed = handle.read(length)
            assert sealed.startswith(vault.MAGIC)
            blob = key.open_bytes(sealed)
            if compressed:
                blob = zstd.ZstdDecompressor().decompress(blob)
            end = offset + count
            assert blob == positions[offset*4:end*4] + frequencies[offset*2:end*2]
            offset = end
        assert offset == len(index.flat_pos) and handle.read() == b""
    reader = bm25.SealedSegmentBM25.open(path, key)
    assert reader is not None
    try:
        for query in ("common", "shift", "shift_carry", "common report", "missing"):
            for scope in (None, list(range(20, 70))):
                assert reader.search(query, 20, allowed_chunks=scope) == index.search(query, 20, allowed_chunks=scope)
    finally:
        reader.close()
    path.unlink()
