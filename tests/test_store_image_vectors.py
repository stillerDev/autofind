from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np

from core.store import Store
from core.vectors import quantize_vector


class StoreImageVectorTests(unittest.TestCase):
    def test_blob_image_search_filters_dimensions_and_orders_by_score(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "index.db", dim=8)
            try:
                rows = [
                    ("image", 10, 2, np.array([1.0, 0.0], dtype=np.float32)),
                    ("image", 11, 2, np.array([0.0, 1.0], dtype=np.float32)),
                    ("image", 20, 3, np.array([1.0, 0.0, 0.0], dtype=np.float32)),
                ]
                store.conn.executemany(
                    "INSERT INTO vectors(owner_type, owner_id, dim, vec) VALUES(?, ?, ?, ?)",
                    [(kind, owner, dim, quantize_vector(vector))
                     for kind, owner, dim, vector in rows],
                )
                store.commit()
                store._image_vec_backend = "blob"

                ids, matrix = store.image_index(dim=2)
                self.assertEqual(ids.tolist(), [10, 11])
                np.testing.assert_allclose(matrix[0], [1.0, 0.0], atol=0.01)
                self.assertEqual(
                    store.knn_images(np.array([1.0, 0.0], dtype=np.float32), 1)[0][0],
                    10,
                )
                self.assertEqual(
                    store.knn_images(np.array([1.0, 0.0, 0.0], dtype=np.float32), 1)[0][0],
                    20,
                )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
