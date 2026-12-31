from __future__ import annotations

import unittest
from unittest import mock

from core import index_workers
from core.config import IndexConfig


class WorkerRuntimeTests(unittest.TestCase):
    def test_worker_init_resets_embedder_when_backend_changes(self):
        state = (
            index_workers._WORKER_CONFIG,
            index_workers._WORKER_EMBEDDER,
            index_workers._WORKER_EMBEDDER_PREFERENCE,
            index_workers._WORKER_EMBEDDER_MODEL_DIR,
            index_workers._WORKER_VISUAL,
        )
        try:
            config = IndexConfig()
            index_workers._WORKER_EMBEDDER = object()
            index_workers._WORKER_EMBEDDER_PREFERENCE = "static"
            index_workers._WORKER_EMBEDDER_MODEL_DIR = str(config.model_dir)
            with mock.patch.object(index_workers, "reset_fallbacks") as reset:
                index_workers.worker_init(config, embedder_preference="hashing")

            self.assertIs(index_workers._WORKER_CONFIG, config)
            self.assertIsNone(index_workers._WORKER_EMBEDDER)
            self.assertEqual(index_workers._WORKER_EMBEDDER_PREFERENCE, "hashing")
            self.assertEqual(
                index_workers._WORKER_EMBEDDER_MODEL_DIR, str(config.model_dir)
            )
            reset.assert_called_once_with()
        finally:
            (
                index_workers._WORKER_CONFIG,
                index_workers._WORKER_EMBEDDER,
                index_workers._WORKER_EMBEDDER_PREFERENCE,
                index_workers._WORKER_EMBEDDER_MODEL_DIR,
                index_workers._WORKER_VISUAL,
            ) = state


if __name__ == "__main__":
    unittest.main()
