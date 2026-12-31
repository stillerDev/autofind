from __future__ import annotations

import unittest

from core.search_fusion import fuse_ranked_channels


class FusionTests(unittest.TestCase):
    def test_allowed_candidates_are_ranked_after_filtering(self):
        scores, channels, maximum = fuse_ranked_channels(
            {"bm25": [1, 2, 3], "fuzzy": [3, 1], "vector": []},
            {1, 3},
            {"bm25": 1.0, "fuzzy": 0.7},
            60,
        )

        self.assertAlmostEqual(scores[1], 1.0 / 61 + 0.7 / 62)
        self.assertAlmostEqual(scores[3], 1.0 / 62 + 0.7 / 61)
        self.assertEqual(channels, {1: ["bm25", "fuzzy"], 3: ["bm25", "fuzzy"]})
        self.assertAlmostEqual(maximum, 1.0 / 61 + 0.7 / 61)

    def test_empty_filtered_result_keeps_source_channel_normalizer(self):
        scores, channels, maximum = fuse_ranked_channels(
            {"bm25": [1], "regex": []}, set(), {}, 60
        )

        self.assertEqual(scores, {})
        self.assertEqual(channels, {})
        self.assertAlmostEqual(maximum, 1.0 / 61)


if __name__ == "__main__":
    unittest.main()
