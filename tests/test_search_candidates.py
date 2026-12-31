from __future__ import annotations

import unittest
from unittest.mock import Mock

from core.search_candidates import (
    bm25_candidates,
    vector_candidates,
    visual_image_candidates,
)


class Bm25CandidateTests(unittest.TestCase):
    def test_prefers_the_ready_in_memory_index(self):
        index = Mock()
        index.search.return_value = [(7, 0.8)]
        store = Mock()
        store.inram_bm25.return_value = index

        result = bm25_candidates(store, "terms", 20, '"terms"*', lambda _: None)

        self.assertEqual(result, [(7, 0.8)])
        index.search.assert_called_once_with("terms", 20)
        store.bm25.assert_not_called()

    def test_widens_thin_strict_results_only_when_broader_is_better(self):
        store = Mock()
        store.inram_bm25.return_value = None
        store.bm25.side_effect = [[(1, 0.8)], [(2, 0.7), (3, 0.6)]]

        result = bm25_candidates(
            store, "two terms", 10, '"two"* AND "terms"*',
            lambda text: '"two"* OR "terms"*',
        )

        self.assertEqual(result, [(2, 0.7), (3, 0.6)])
        self.assertEqual(
            [call.args[0] for call in store.bm25.call_args_list],
            ['"two"* AND "terms"*', '"two"* OR "terms"*'],
        )

    def test_keeps_strict_results_when_fallback_is_not_better(self):
        store = Mock()
        store.inram_bm25.return_value = None
        store.bm25.side_effect = [[(1, 0.8), (2, 0.7)], [(3, 0.6)]]

        result = bm25_candidates(
            store, "two terms", 10, "strict", lambda _: "broad"
        )

        self.assertEqual(result, [(1, 0.8), (2, 0.7)])

    def test_empty_text_does_not_query_store(self):
        store = Mock()

        self.assertEqual(bm25_candidates(store, "", 10, None, lambda _: None), [])
        store.inram_bm25.assert_not_called()


class VectorCandidateTests(unittest.TestCase):
    def test_encodes_query_and_passes_vector_and_limit_to_store(self):
        embedder = Mock()
        embedder.encode_query.return_value = "encoded-query-vector"
        store = Mock()
        store.knn.return_value = [(4, 0.9)]

        result = vector_candidates(store, embedder, "budget report", 32)

        self.assertEqual(result, [(4, 0.9)])
        embedder.encode_query.assert_called_once_with("budget report")
        store.knn.assert_called_once_with("encoded-query-vector", 32)

    def test_visual_candidates_require_a_text_encoder(self):
        store = Mock()

        self.assertEqual(visual_image_candidates(store, object(), "dashboard", 12), [])
        store.knn_images.assert_not_called()

    def test_visual_candidates_preserve_empty_encoder_result(self):
        visual = Mock()
        visual.encode_text.return_value = None
        store = Mock()

        self.assertEqual(visual_image_candidates(store, visual, "dashboard", 12), [])
        store.knn_images.assert_not_called()

    def test_visual_candidates_forward_encoded_query(self):
        visual = Mock()
        visual.encode_text.return_value = "visual-vector"
        store = Mock()
        store.knn_images.return_value = [(8, 0.91)]

        result = visual_image_candidates(store, visual, "dashboard", 12)

        self.assertEqual(result, [(8, 0.91)])
        visual.encode_text.assert_called_once_with("dashboard")
        store.knn_images.assert_called_once_with("visual-vector", 12)


if __name__ == "__main__":
    unittest.main()
