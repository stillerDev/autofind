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

    def test_live_twin_existence_avoids_payload_and_keeps_stale_fallback(self):
        from core.embed import HashingEmbedder
        from core.store import Store

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            digest = b"same-digest"
            stale = root / "stale.png"
            live = root / "live.png"
            alias = root / "alias.png"
            for path in (stale, live, alias):
                path.write_bytes(b"same bytes")
            thumb = b"x" * (512 * 1024)
            embedder = HashingEmbedder()
            with Store(root / "index.db", embedder.name, embedder.dim) as store:
                for path in (stale, live):
                    stamp = path.stat()
                    fid = store.upsert_file(str(path), stamp.st_size, stamp.st_mtime, digest, "image")
                    store.upsert_image(str(path), fid, digest, 1, 1, stamp.st_size,
                                       stamp.st_mtime, thumb, "ocr", "test", None)
                stamp = alias.stat()
                store.record_name_only(str(alias), stamp.st_size, stamp.st_mtime, digest, "image")
                store.commit()
                stale.unlink()
                trace = []
                store.conn.set_trace_callback(trace.append)
                try:
                    self.assertTrue(store.has_live_image_twin(digest, str(alias)))
                    self.assertTrue(store.image_payload_available(str(alias)))
                finally:
                    store.conn.set_trace_callback(None)
                self.assertTrue(any("SELECT path,size,mtime FROM images" in sql for sql in trace))
                self.assertFalse(any("SELECT * FROM images" in sql for sql in trace))
                full = store.live_image_twin(digest, str(alias))
                self.assertEqual(full["path"], str(live))
                self.assertEqual(full["thumb"], thumb)
                self.assertEqual(full["ocr_text"], "ocr")
                # The public payload lookup and narrow check share the same
                # timestamp/size proof, including an exhausted stale family.
                live.write_bytes(b"changed size")
                self.assertFalse(store.has_live_image_twin(digest, str(alias)))
                self.assertIsNone(store.live_image_twin(digest, str(alias)))
                self.assertFalse(store.image_payload_available(str(alias)))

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
