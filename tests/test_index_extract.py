from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from core.chunker import normalize
from core.config import IndexConfig
from core.embed.hashing import HashingEmbedder
from core.index_extract import _extract_image_job, _extract_text_job


class WorkerTextExtractionTests(unittest.TestCase):
    def test_unknown_binary_kind_stays_name_only_without_reading(self):
        entry = SimpleNamespace(path="program.bin", size=40, kind="other")
        with mock.patch("builtins.open", side_effect=AssertionError("unexpected read")):
            result = _extract_text_job(entry, IndexConfig())
        self.assertEqual(result["status"], "name-only")
        self.assertEqual(result["digest"], "")

    def test_plain_file_prepares_digest_text_chunks_and_vector(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "notes.txt"
            data = ("AutoFind notes and document content.\n" * 8).encode("utf-8")
            path.write_bytes(data)
            stat = path.stat()
            entry = SimpleNamespace(
                path=str(path), size=stat.st_size, mtime=stat.st_mtime, kind="text"
            )
            config = IndexConfig(home=Path(tmp) / "home")

            with mock.patch(
                "core.index_extract._worker_embedder", return_value=HashingEmbedder()
            ):
                result = _extract_text_job(entry, config)

        self.assertEqual(result["digest"], hashlib.sha256(data).digest())
        self.assertEqual(result["text"], normalize(data.decode()))
        self.assertTrue(result["spans"])
        self.assertIsInstance(result["vector"], bytes)
        self.assertTrue(result["packed"])

    def test_image_ocr_result_keeps_text_engine_boxes_and_embedding_payload(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            config = IndexConfig(home=Path(tmp) / "home")
            config.ocr_enabled = True
            entry = SimpleNamespace(
                path="screenshot.png", size=16, mtime=1.0, kind="image"
            )
            boxes = [{"x": 1, "y": 2, "w": 3, "h": 4, "text": "AutoFind"}]
            ocr_result = SimpleNamespace(
                text="AutoFind search results", engine="test-engine", boxes=boxes
            )
            with (
                mock.patch("core.index_extract.load_image", return_value=Image.new("RGB", (2, 2))),
                mock.patch("core.index_extract.sha256_file", return_value=b"image-digest"),
                mock.patch("core.index_extract.dhash", return_value=7),
                mock.patch("core.index_extract._worker_twin_image", return_value=None),
                mock.patch("core.index_extract.lifespan.on_battery", return_value=False),
                mock.patch("core.index_extract.ocr_image", return_value=ocr_result),
                mock.patch("core.index_extract._worker_visual", return_value=None),
                mock.patch(
                    "core.index_extract._worker_embedder", return_value=HashingEmbedder()
                ),
            ):
                result = _extract_image_job(entry, config)

        self.assertEqual(result["digest"], b"image-digest")
        self.assertEqual(result["ocr_text"], ocr_result.text)
        self.assertEqual(result["engine"], "test-engine")
        self.assertEqual(json.loads(result["ocr_boxes"]), boxes)
        self.assertTrue(result["spans"])
        self.assertIsInstance(result["vector"], bytes)
        self.assertIsInstance(result["visual"], bytes)


if __name__ == "__main__":
    unittest.main()
