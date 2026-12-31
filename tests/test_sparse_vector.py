import numpy as np

from core import filevec


def original_lut(bits, q):
    rows, cols = bits.shape
    q = np.asarray(q, dtype=np.float32).reshape(-1)
    if not rows or cols * 8 < q.shape[0]:
        return np.zeros(rows, dtype=np.float32)
    padded = np.zeros(cols * 8, dtype=np.float32)
    padded[: q.shape[0]] = q
    patterns = np.arange(256, dtype=np.uint8)
    signs = (((patterns[:, None] >> (7 - np.arange(8))) & 1).astype(np.float32) * 2.0) - 1.0
    tables = (signs @ padded.reshape(cols, 8).T).T
    scores = np.zeros(rows, dtype=np.float32)
    for b in range(cols):
        scores += tables[b][bits[:, b]]
    return scores


def test_sparse_dense_exact_scores():
    rng = np.random.default_rng(42)
    bits = rng.integers(0, 256, (1000, 48), dtype=np.uint8)
    for dim in [7, 127, 383, 384]:
        for n in [0, 1, 7, dim]:
            q = np.zeros(dim, np.float32)
            ix = rng.choice(dim, n, replace=False)
            q[ix] = rng.normal(size=n)
            assert np.array_equal(filevec.lut_scores(bits, q), original_lut(bits, q))


def test_tiled_large_filevec_exact_scores_and_rank():
    from core.store import Store

    rng = np.random.default_rng(42)
    # Cross the tile boundary and include repeated vectors, non-byte-aligned
    # queries, all-zero query ties, sparse queries and strided arrays.
    bits = rng.integers(0, 256, (132_107, 48), dtype=np.uint8)
    bits[::19] = bits[0]
    ids = np.arange(len(bits), dtype=np.int64) * 2 + 1
    queries = [rng.normal(size=dim).astype(np.float32) for dim in (31, 383, 384)]
    sparse = np.zeros(384, np.float32)
    sparse[::23] = rng.normal(size=len(sparse[::23]))
    queries += [sparse, np.zeros(384, np.float32), np.full(384, np.nan, np.float32)]

    class FakeStore:
        def packed_index(self):
            return ids, bits

    for q in queries:
        ref = original_lut(bits, q)
        actual = filevec.lut_scores(bits, q)
        assert actual.tobytes() == ref.tobytes()
        for take in (1, 25, 100):
            top = np.argpartition(-ref, take - 1)[:take]
            top = top[np.argsort(-ref[top])]
            expected = [(int(ids[i]), float(ref[i])) for i in top]
            ranked = Store.knn(FakeStore(), q, take)
            assert [i for i, _ in ranked] == [i for i, _ in expected]
            assert np.array([s for _, s in ranked]).tobytes() == np.array([s for _, s in expected]).tobytes()
    reversed_bits = bits[::-1]
    assert filevec.lut_scores(reversed_bits, queries[2]).tobytes() == original_lut(reversed_bits, queries[2]).tobytes()
