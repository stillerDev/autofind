from __future__ import annotations

import unittest

from core.index_content import chunk_text


class ChunkedContentTests(unittest.TestCase):
    def test_normalization_and_spans_stay_aligned_with_chunks(self):
        content = chunk_text("  alpha\r\nbeta gamma  ", 8, 2)

        self.assertEqual(content.text, "alpha\nbeta gamma")
        self.assertTrue(content.spans)
        self.assertEqual(
            content.chunks,
            [content.text[start:end] for start, end in content.spans],
        )

    def test_empty_content_has_no_chunks(self):
        content = chunk_text(" \r\n ", 8, 2)

        self.assertEqual(content.text, "")
        self.assertEqual(content.spans, [])
        self.assertEqual(content.chunks, [])


if __name__ == "__main__":
    unittest.main()
