"""Compact BM25 builder must preserve the existing CSR and persisted readers."""

import random

import numpy as np
import pytest

from core import bm25, vault


def assert_same(a, b):
    for name in ("ids", "doc_len", "vocab_offsets", "indptr", "flat_pos", "flat_tfs"):
        np.testing.assert_array_equal(getattr(a, name), getattr(b, name))
        assert getattr(a, name).dtype == getattr(b, name).dtype
    assert a.avgdl == b.avgdl
    assert a.vocab_blob == b.vocab_blob


def test_compact_builder_csr_and_query_parity(monkeypatch):
    rng = random.Random(2027)
    rows = []
    terms = ["shift_carry", "invoice", "project", "проект", "文件", "Σ", "ß", "common"]
    for i in range(650):
        text = " ".join(rng.choices(terms, k=i%23))
        text += " "+ " ".join(f"identifier{i}h{j}" for j in range(i%4))
        rows.append((i*3+8,text))
    # Boundaries: uint16 singleton tf, empty document, int64 chunk id.
    rows += [(2**33,"repeated "*65535), (2**33+1,""), (2**33+2,"alpha")]
    monkeypatch.setenv("AUTOFIND_COMPACT_BM25_BUILD","0")
    baseline = bm25.InRamBM25.build(iter(rows))
    monkeypatch.setenv("AUTOFIND_COMPACT_BM25_BUILD","1")
    candidate = bm25.InRamBM25.build(iter(rows))
    assert_same(baseline, candidate)
    for query in ("shift_carry","invoice project","проект","文件","Σ","ß",
                  "ident","identifier21","repeated","alpha","missing",""):
        for subset in (None, [], [i for i, t in rows[::5]]):
            assert candidate.search(query,20,allowed_chunks=subset) == baseline.search(
                query,20,allowed_chunks=subset)
    assert_same(
        bm25.InRamBM25.from_arrays(candidate.to_arrays()), baseline
    )
    assert_same(bm25.InRamBM25.build(iter([])), bm25.InRamBM25.from_arrays(
        bm25.InRamBM25.build(iter([])).to_arrays()))


def test_compact_overflow_rejected_as_before(monkeypatch):
    for flag in ("0","1"):
        monkeypatch.setenv("AUTOFIND_COMPACT_BM25_BUILD",flag)
        with pytest.raises(OverflowError):
            bm25.InRamBM25.build([(1, "too_many "*65536)])


def test_compact_mmap_and_sealed_sidecar_parity(tmp_path, monkeypatch):
    rows = [(i+1, f"common invoice project{i%5} unique{i} "+ "project "* (i%7))
            for i in range(90)]
    monkeypatch.setenv("AUTOFIND_COMPACT_BM25_BUILD","0")
    baseline = bm25.InRamBM25.build(rows)
    monkeypatch.setenv("AUTOFIND_COMPACT_BM25_BUILD","1")
    index = bm25.InRamBM25.build(rows)
    index.fingerprint = (90,90,1)
    prefix = tmp_path / "cache"
    index.write_memmap_sidecar(prefix)
    index.attach_memmap(prefix)
    assert isinstance(index.flat_pos, np.memmap)
    assert_same(index, baseline)
    secret = vault.Vault(b"v"*32)
    path = tmp_path / "sealed"
    bm25.write_sealed_segments(path,index,secret,seg_postings=23)
    reader = bm25.SealedSegmentBM25.open(path,secret)
    assert reader is not None
    try:
        assert reader.fingerprint == index.fingerprint
        for query in ("common","invoice project","unique","project3","missing"):
            for subset in (None, [1,2,6,9,13,22,44,55]):
                assert reader.search(query,20,allowed_chunks=subset) == baseline.search(
                    query,20,allowed_chunks=subset)
    finally:
        reader.close()
        del index
