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
