from __future__ import annotations

import unittest

from core.index_results import FileResult


class FileResultTests(unittest.TestCase):
    def test_payloads_distinguish_success_skip_and_partial_image(self):
        self.assertEqual(FileResult.from_payload("doc", {"digest": b"x"}).outcome, "success")
        self.assertEqual(
            FileResult.from_payload("doc", {"status": "no-text"}).outcome,
            "skip",
        )
        self.assertEqual(
            FileResult.from_payload("image", {"text": "", "ocr_text": ""}).outcome,
            "partial",
        )
        self.assertEqual(
            FileResult.from_payload("other", {"status": "name-only"}).outcome,
            "success",
        )

    def test_error_outcome_is_recorded_and_releases_new_path_marker(self):
        from unittest.mock import Mock

        from core.indexer import IndexStats, _store_prepared

        entry = Mock(path="broken.txt")
        store = Mock()
        stats = IndexStats()
        result = FileResult.failed("ValueError: malformed file")

        self.assertEqual(_store_prepared(entry, result, store, stats), "error")
        self.assertEqual(stats.failed, 1)
        self.assertEqual(stats.errors, [("broken.txt", "ValueError: malformed file")])
        store.end_new.assert_called_once_with("broken.txt")
    def test_worker_failure_is_explicit_and_keeps_its_diagnostic(self):
        result = FileResult.failed("ValueError: bad document")
        self.assertEqual(result.outcome, "error")
        self.assertEqual(result.error, "ValueError: bad document")

    def test_legacy_payload_mapping_access_is_preserved(self):
        result = FileResult.from_payload("doc", {"digest": b"x", "timing": {"read": 1.0}})
        self.assertEqual(result["digest"], b"x")
        self.assertEqual(result.get("timing"), {"read": 1.0})


if __name__ == "__main__":
    unittest.main()
