from __future__ import annotations

import unittest

from core.index_decide import metadata_is_unchanged
from core.scanner import FileEntry


class MetadataDecisionTests(unittest.TestCase):
    def setUp(self):
        self.entry = FileEntry("document.txt", 12, 4.0, "text")

    def test_missing_or_uninitialized_metadata_requires_processing(self):
        self.assertFalse(metadata_is_unchanged(self.entry, None))
        self.assertFalse(metadata_is_unchanged(self.entry, {"size": None, "mtime": 4.0}))

    def test_equal_size_and_sub_microsecond_mtime_delta_skips_processing(self):
        self.assertTrue(
            metadata_is_unchanged(
                self.entry, {"size": 12, "mtime": 4.0 + 0.5e-6}
            )
        )

    def test_size_or_mtime_mismatch_requires_processing(self):
        self.assertFalse(metadata_is_unchanged(self.entry, {"size": 13, "mtime": 4.0}))
        self.assertFalse(metadata_is_unchanged(self.entry, {"size": 12, "mtime": 4.0 + 1e-6}))


if __name__ == "__main__":
    unittest.main()
