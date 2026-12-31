"""The SQL pHash prefilter can only reject mathematically impossible candidates."""
import random
import sqlite3

import numpy as np
import pytest

from core import search
from core.group import hamming


class _ImageStore:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE images(id INTEGER PRIMARY KEY, phash INTEGER)")


@pytest.mark.parametrize("source", [1, (1 << 63) - 1, 0x53F4567891234567, -1, -(1 << 63), 1 << 70])
def test_sql_phash_nomination_is_exact(source):
    store = _ImageStore()
    rng = random.Random(42)
    values = [None, 0, "", b"", b"123", 123.75, -3.2, -1, -(1 << 63)]
    values.extend(rng.getrandbits(63) for _ in range(5000))
    if 0 < source < 1 << 63:
        # Exactly eight mismatches can occur across eight distinct blocks.
        values.extend(source ^ sum(1 << (7 * shift) for shift in range(offset, offset + 8))
                      for offset in (0, 1))
        values.append(source ^ sum(1 << (7 * shift) for shift in range(9)))
        values.extend(source ^ sum(1 << bit for bit in rng.sample(range(63), rng.randrange(0, 13)))
                      for _ in range(1000))
    try:
        # Negative IDs and ids beyond exact float representation ensure no
        # implicit float conversion can affect the final membership result.
        ids = np.array([-(1 << 60) + i if i % 2 else (1 << 60) + i
                        for i in range(len(values))], dtype=np.int64)
        store.conn.executemany("INSERT INTO images VALUES (?,?)",
                               [(int(fid), phash) for fid, phash in zip(ids, values)])
        rows = store.conn.execute("SELECT id, phash FROM images").fetchall()
        expected = {int(fid) for fid, phash in rows
                    if (other := int(phash or 0)) and hamming(other, source) <= search.SIMILAR_MAX_HAMMING}
        selected = search._similar_phash_ids(store, source)
        assert set(selected) == expected
        assert np.isin(ids, selected).tolist() == [int(fid) in expected for fid in ids]
    finally:
        store.conn.close()


def test_phash_prefilter_does_not_hide_malformed_rows():
    store = _ImageStore()
    try:
        store.conn.execute("INSERT INTO images VALUES (1,'not a hash')")
        with pytest.raises(ValueError):
            search._similar_phash_ids(store, 1)
    finally:
        store.conn.close()


def test_configured_larger_hamming_threshold_falls_back(monkeypatch):
    store = _ImageStore()
    try:
        source = 1
        nine_mismatches = source ^ sum(1 << (7 * shift) for shift in range(9))
        store.conn.execute("INSERT INTO images VALUES (?, ?)", (10, nine_mismatches))
        monkeypatch.setattr(search, "SIMILAR_MAX_HAMMING", 9)
        assert search._similar_phash_ids(store, source) == [10]
    finally:
        store.conn.close()
