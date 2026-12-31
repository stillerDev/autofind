from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from core.index_image_dedupe import find_twin_image, same_pixels


class ImageDedupeTests(unittest.TestCase):
    def test_digest_match_precedes_perceptual_hash_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "index.db"
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    "CREATE TABLE images "
                    "(id INTEGER PRIMARY KEY, path TEXT, sha256 TEXT, phash INTEGER)"
                )
                conn.executemany(
                    "INSERT INTO images(path, sha256, phash) VALUES (?, ?, ?)",
                    [("phash.png", "other", 7), ("digest.png", "wanted", 9)],
                )
                conn.commit()
            finally:
                conn.close()

            self.assertEqual(find_twin_image(db_path, "wanted", 7), "digest.png")
            self.assertEqual(find_twin_image(db_path, "absent", 7), "phash.png")

    def test_missing_image_table_is_a_cache_miss(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "index.db"
            sqlite3.connect(db_path).close()
            self.assertIsNone(find_twin_image(db_path, "wanted", 7))

    def test_exact_pixel_comparison_checks_size_mode_and_content(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "first.png"
            equal = root / "equal.png"
            different = root / "different.png"
            other_size = root / "other-size.png"
            Image.new("RGB", (2, 2), "red").save(first)
            Image.new("RGB", (2, 2), "red").save(equal)
            Image.new("RGB", (2, 2), "blue").save(different)
            Image.new("RGB", (3, 2), "red").save(other_size)

            self.assertTrue(same_pixels(str(first), str(equal)))
            self.assertFalse(same_pixels(str(first), str(different)))
            self.assertFalse(same_pixels(str(first), str(other_size)))
            self.assertFalse(same_pixels(str(first), str(root / "missing.png")))


if __name__ == "__main__":
    unittest.main()
