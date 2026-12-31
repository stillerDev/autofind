from __future__ import annotations

import hashlib
import json
import os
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

    def test_python_fallback_omits_decode_only_for_same_digest_or_size_policy(self):
        from core.extract.plain import extract_plain_bytes
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "notes.txt"
            data = b"sample document content " * 8
            path.write_bytes(data)
            digest = hashlib.sha256(data).digest()
            entry = SimpleNamespace(path=str(path), size=len(data), kind="text", indexed_digest=digest)
            config = IndexConfig(home=Path(tmp) / "home")
            embedder = HashingEmbedder()
            with (
                mock.patch("core.index_extract._native_reader", return_value=None),
                mock.patch("core.index_extract.extract_plain_bytes", wraps=extract_plain_bytes) as decode,
            ):
                result = _extract_text_job(entry, config, embedder=embedder)
                self.assertEqual(result["status"], "same-content")
                decode.assert_not_called()
                forced = _extract_text_job(entry, config, embedder=embedder, allow_reuse=False)
                self.assertEqual(forced["text"], normalize(data.decode()))
                self.assertEqual(decode.call_count, 1)
                entry.indexed_digest = bytes(32)
                changed = _extract_text_job(entry, config, embedder=embedder)
                self.assertEqual(changed["digest"], digest)
                self.assertEqual(decode.call_count, 2)
                config.content_skip_over_mb = 1
                entry.size = 2 * 1024**2
                result = _extract_text_job(entry, config, embedder=embedder)
                self.assertEqual(result["status"], "no-text")
                self.assertEqual(result["digest"], digest)
                self.assertEqual(decode.call_count, 2)

    def test_python_fallback_scanned_size_is_only_a_buffer_hint(self):
        data = b"sample document content\n" * 100_000
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "notes.txt"
            path.write_bytes(data)
            config = IndexConfig(home=Path(tmp) / "home")
            with mock.patch("core.index_extract._native_reader", return_value=None):
                for scanned_size in (1, 4095, 65_535, len(data), 30 * 1024**2):
                    for cap in (0, 1, 4096, 65_536, 1024**2 + 1, len(data) + 1):
                        with self.subTest(scanned_size=scanned_size, cap=cap):
                            config.max_file_bytes = cap
                            expected = hashlib.sha256(data[:cap]).digest()
                            entry = SimpleNamespace(path=str(path), size=scanned_size,
                                                    kind="text", indexed_digest=expected)
                            result = _extract_text_job(entry, config, embedder=HashingEmbedder())
                            self.assertEqual(result["status"], "same-content")
                            self.assertEqual(result["digest"], expected)
                # Force extraction still sees the complete capped prefix.
                config.max_file_bytes = 9000
                entry.size = 1
                result = _extract_text_job(entry, config, embedder=HashingEmbedder(),
                                           allow_reuse=False)
                self.assertEqual(result["digest"], hashlib.sha256(data[:9000]).digest())
                self.assertEqual(result["text"], normalize(data[:9000].decode()))

    def test_delimited_worker_hash_only_preserves_force_and_content_policy(self):
        from core.extract import delimited

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "notes.tsv"
            data = b"name\tvalue\n" + b"sample\t42\n" * 110_000
            path.write_bytes(data)
            digest = hashlib.sha256(data).digest()
            entry = SimpleNamespace(
                path=str(path), size=len(data), kind="text", indexed_digest=digest,
            )
            config = IndexConfig(home=Path(tmp) / "home")
            embedder = HashingEmbedder()
            with mock.patch.object(
                delimited, "_extract_delimited_data", wraps=delimited._extract_delimited_data,
            ) as parse:
                same = _extract_text_job(entry, config, embedder=embedder)
                self.assertEqual(same["status"], "same-content")
                self.assertEqual(same["digest"], digest)
                parse.assert_not_called()

                forced = _extract_text_job(entry, config, embedder=embedder, allow_reuse=False)
                self.assertIn('name = "sample"', forced["text"])
                self.assertEqual(forced["digest"], digest)
                parse.assert_called_once()

                entry.indexed_digest = bytes(32)
                changed = _extract_text_job(entry, config, embedder=embedder)
                self.assertEqual(changed["text"], forced["text"])
                self.assertEqual(changed["digest"], digest)
                self.assertEqual(parse.call_count, 2)

                config.content_skip_over_mb = 1
                omitted = _extract_text_job(entry, config, embedder=embedder)
                self.assertEqual(omitted["status"], "no-text")
                self.assertEqual(omitted["digest"], digest)
                self.assertEqual(parse.call_count, 2)
                entry.indexed_digest = digest
                same_omitted = _extract_text_job(entry, config, embedder=embedder)
                self.assertEqual(same_omitted["status"], "same-content")
                self.assertEqual(same_omitted["digest"], digest)
                self.assertEqual(parse.call_count, 2)

    def test_nonplain_size_policy_avoids_parser_but_keeps_full_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = b"container sample " * 70_000
            config = IndexConfig(home=Path(tmp) / "home")
            config.max_file_bytes = 128
            config.ocr_enabled = True
            encoder = HashingEmbedder()
            for kind, suffix in (("pdf", ".pdf"), ("docx", ".docx"), ("archive", ".zip")):
                with self.subTest(kind=kind):
                    path = Path(tmp) / f"notes{suffix}"
                    path.write_bytes(data)
                    digest = hashlib.sha256(data).digest()
                    entry = SimpleNamespace(
                        path=str(path), size=len(data), kind=kind, indexed_digest=None,
                    )
                    with mock.patch("core.index_extract.extract_text", return_value="sample contents") as parse:
                        config.content_skip_over_mb = 1
                        omitted = _extract_text_job(entry, config, embedder=encoder)
                        self.assertEqual(omitted["status"], "no-text")
                        self.assertEqual(omitted["digest"], digest)
                        parse.assert_not_called()

                        entry.indexed_digest = digest
                        touched = _extract_text_job(entry, config, embedder=encoder)
                        self.assertEqual(touched["status"], "same-content")
                        parse.assert_not_called()

                        updated = data + b"tail"
                        path.write_bytes(updated)
                        entry.size = len(updated)
                        changed = _extract_text_job(entry, config, embedder=encoder)
                        self.assertEqual(changed["status"], "no-text")
                        self.assertEqual(changed["digest"], hashlib.sha256(updated).digest())
                        parse.assert_not_called()
                        forced_omitted = _extract_text_job(entry, config, embedder=encoder, allow_reuse=False)
                        self.assertEqual(forced_omitted["status"], "no-text")
                        parse.assert_not_called()

                        # Ordinary/forced indexing remains a parser operation,
                        # passing the existing per-kind OCR setting unchanged.
                        config.content_skip_over_mb = 0
                        forced = _extract_text_job(entry, config, embedder=encoder, allow_reuse=False)
                        self.assertEqual(forced["text"], "sample contents")
                        self.assertEqual(forced["digest"], hashlib.sha256(updated).digest())
                        parse.assert_called_once_with(
                            str(path), kind, config.max_file_bytes, ocr=True,
                        )

                        # The threshold remains strict: exactly 1 MiB is
                        # eligible for full extraction under a 1 MiB limit.
                        parse.reset_mock()
                        config.content_skip_over_mb = 1
                        at_limit = data[:1024**2]
                        path.write_bytes(at_limit)
                        entry.size = len(at_limit)
                        eligible = _extract_text_job(entry, config, embedder=encoder)
                        self.assertEqual(eligible["text"], "sample contents")
                        self.assertEqual(eligible["digest"], hashlib.sha256(at_limit).digest())
                        parse.assert_called_once_with(
                            str(path), kind, config.max_file_bytes, ocr=True,
                        )

    def test_normalized_hashing_path_releases_original_before_chunking(self):
        import weakref

        from core.chunker import chunk_spans

        class TrackedText(str):
            pass

        raw = ("sample \u041f\u0440\u0438\u0432\u0435\u0442 \r\n" * 8000) + "end"
        digest = hashlib.sha256(raw.encode()).digest()
        refs = []

        def reader(*_args):
            source = TrackedText(raw)
            refs.append(weakref.ref(source))
            return source, digest

        def checked_spans(text, size, overlap):
            self.assertIsNone(refs[-1](), "old CRLF document must be released")
            return chunk_spans(text, size, overlap)

        entry = SimpleNamespace(path="large.txt", size=len(raw.encode()), kind="text")
        with (
            mock.patch("core.index_extract._native_reader", return_value=reader),
            mock.patch("core.index_extract.chunk_spans", side_effect=checked_spans),
        ):
            result = _extract_text_job(entry, IndexConfig(), embedder=HashingEmbedder())
        self.assertEqual(result["text"], normalize(raw))
        self.assertEqual(result["digest"], digest)
        self.assertEqual(result["spans"], chunk_spans(normalize(raw)))

    def test_normalized_custom_encoder_keeps_list_contract_without_raw_copy(self):
        import weakref

        import numpy as np

        class TrackedText(str):
            pass

        raw = "  sample text \r\n" * 8000
        digest = hashlib.sha256(raw.encode()).digest()
        refs = []

        def reader(*_args):
            source = TrackedText(raw)
            refs.append(weakref.ref(source))
            return source, digest

        def encode(passages):
            self.assertIsNone(refs[-1](), "custom encoder must not retain raw CRLF")
            self.assertIsInstance(passages, list)
            return np.ones((len(passages), 8), dtype=np.float32)

        encoder = mock.Mock()
        encoder.encode_passages.side_effect = encode
        entry = SimpleNamespace(path="large.txt", size=len(raw.encode()), kind="text")
        with mock.patch("core.index_extract._native_reader", return_value=reader):
            result = _extract_text_job(entry, IndexConfig(), embedder=encoder)
        self.assertEqual(result["text"], normalize(raw))
        self.assertEqual(result["digest"], digest)
        encoder.encode_passages.assert_called_once()

    def test_whitespace_precheck_matches_strip_without_dropping_unicode_content(self):
        for text in ("", " \t\n\u2003\u2028", " \u200b ", " \U0001f600 \r\n"):
            with self.subTest(text=text):
                digest = hashlib.sha256(text.encode()).digest()
                reader = mock.Mock(return_value=(text, digest))
                with mock.patch("core.index_extract._native_reader", return_value=reader):
                    result = _extract_text_job(
                        SimpleNamespace(path="whitespace.txt", size=len(text.encode()), kind="text"),
                        IndexConfig(), embedder=HashingEmbedder(),
                    )
                self.assertEqual(result["digest"], digest)
                if text.strip():
                    self.assertEqual(result["text"], normalize(text))
                else:
                    self.assertEqual(result["status"], "no-text")

    def test_old_native_binary_receives_only_original_arguments(self):
        text = "sample document " * 8
        digest = hashlib.sha256(text.encode()).digest()
        entry = SimpleNamespace(path="notes.txt", size=len(text), kind="text", indexed_digest=digest)
        legacy = mock.Mock(return_value=(text, digest))
        with (
            mock.patch("core.index_extract._native_reader", return_value=legacy),
            mock.patch("core.index_extract._native_read_hints", return_value=False),
        ):
            result = _extract_text_job(entry, IndexConfig())
        self.assertEqual(result["status"], "same-content")
        legacy.assert_called_once_with(entry.path, IndexConfig().max_file_bytes)

    def test_new_native_binary_receives_digest_hint(self):
        digest = hashlib.sha256(b"sample document").digest()
        entry = SimpleNamespace(path="notes.txt", size=32, kind="text", indexed_digest=digest)
        reader = mock.Mock(return_value=(None, digest))
        with (
            mock.patch("core.index_extract._native_reader", return_value=reader),
            mock.patch("core.index_extract._native_read_hints", return_value=True),
        ):
            result = _extract_text_job(entry, IndexConfig())
        self.assertEqual(result["status"], "same-content")
        reader.assert_called_once_with(entry.path, IndexConfig().max_file_bytes, digest, False)

    def test_exact_self_twin_uses_first_snapshot_digest_evidence(self):
        from PIL import Image

        entry = SimpleNamespace(path="self.png", kind="image", size=16, mtime=1.0)
        with (
            mock.patch("core.index_extract.load_image", return_value=Image.new("RGB", (2, 2))),
            mock.patch("core.index_extract.sha256_file", return_value=b"digest"),
            mock.patch("core.index_extract.dhash", return_value=7),
            mock.patch("core.index_extract._worker_twin_image", return_value=(entry.path, True)) as twin,
        ):
            with tempfile.TemporaryDirectory() as tmp:
                result = _extract_image_job(entry, IndexConfig(home=Path(tmp) / "home"))
        self.assertEqual(result["status"], "same-content")
        twin.assert_called_once()

    def test_exact_byte_twin_rehash_skips_redundant_pixel_decode(self):
        from PIL import Image

        entry = SimpleNamespace(path="copy.png", kind="image", size=16, mtime=1.0)
        for twin_digest, expected_status in ((b"digest", "seen-image"), (b"stale", None)):
            with (
                self.subTest(twin_digest=twin_digest),
                mock.patch("core.index_extract.load_image", return_value=Image.new("RGB", (2, 2))),
                mock.patch("core.index_extract.sha256_file", side_effect=[b"digest", twin_digest]) as hash_file,
                mock.patch("core.index_extract.dhash", return_value=7),
                mock.patch("core.index_extract._worker_twin_image", side_effect=[("twin.png", True), "twin.png"]) as twin,
                mock.patch("core.index_extract._same_pixels", return_value=False) as same_pixels,
                mock.patch("core.index_extract._worker_visual", return_value=None),
            ):
                with tempfile.TemporaryDirectory() as tmp:
                    result = _extract_image_job(entry, IndexConfig(home=Path(tmp) / "home", ocr_enabled=False))
                self.assertEqual(result.get("status"), expected_status)
                self.assertEqual(hash_file.call_count, 2)
                if expected_status:
                    same_pixels.assert_not_called()
                    self.assertEqual(twin.call_count, 2)
                else:
                    same_pixels.assert_called_once_with(entry.path, "twin.png")
                    self.assertEqual(twin.call_count, 1)

    def test_changed_exact_twin_can_still_take_verified_pixel_fallback(self):
        from PIL import Image

        entry = SimpleNamespace(path="copy.png", kind="image", size=16, mtime=1.0)
        with (
            mock.patch("core.index_extract.load_image", return_value=Image.new("RGB", (2, 2))),
            mock.patch("core.index_extract.sha256_file", side_effect=[b"digest", b"new", b"new"]) as hash_file,
            mock.patch("core.index_extract.dhash", return_value=7),
            mock.patch("core.index_extract._worker_twin_image", side_effect=[("twin.png", True), "twin.png"]),
            mock.patch("core.index_extract._same_pixels", return_value=True) as pixels,
        ):
            with tempfile.TemporaryDirectory() as tmp:
                result = _extract_image_job(entry, IndexConfig(home=Path(tmp) / "home", ocr_enabled=False))
        self.assertEqual(result["status"], "seen-image")
        self.assertEqual(hash_file.call_count, 3)
        pixels.assert_called_once_with(entry.path, "twin.png")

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
            image = Image.new("RGB", (2, 2))
            kwargs = {
                "cjk": config.ocr_cjk,
                "cjk_model": config.ocr_cjk_model,
                "cjk_keys": config.ocr_cjk_keys,
            }
            for mode in ("0", "1"):
                with self.subTest(reuse=mode):
                    with (
                        mock.patch.dict(os.environ, {"AUTOFIND_REUSE_OCR_IMAGE": mode}),
                        mock.patch("core.index_extract.load_image", return_value=image),
                        mock.patch("core.index_extract.sha256_file", return_value=b"image-digest"),
                        mock.patch("core.index_extract.dhash", return_value=7),
                        mock.patch("core.index_extract._worker_twin_image", return_value=None),
                        mock.patch("core.index_extract.lifespan.on_battery", return_value=False),
                        mock.patch("core.index_extract.ocr_image", return_value=ocr_result) as path_ocr,
                        mock.patch("core.index_extract.ocr_page", return_value=ocr_result) as page_ocr,
                        mock.patch("core.index_extract._worker_visual", return_value=None),
                        mock.patch(
                            "core.index_extract._worker_embedder", return_value=HashingEmbedder()
                        ),
                    ):
                        result = _extract_image_job(entry, config)

                    if mode == "1":
                        page_ocr.assert_called_once_with(
                            image, config.ocr_languages, config.ocr_engine, **kwargs
                        )
                        path_ocr.assert_not_called()
                    else:
                        path_ocr.assert_called_once_with(
                            entry.path, config.ocr_languages, config.ocr_engine, **kwargs
                        )
                        page_ocr.assert_not_called()
                    self.assertEqual(result["digest"], b"image-digest")
                    self.assertEqual(result["ocr_text"], ocr_result.text)
                    self.assertEqual(result["engine"], "test-engine")
                    self.assertEqual(json.loads(result["ocr_boxes"]), boxes)
                    self.assertTrue(result["spans"])
                    self.assertIsInstance(result["vector"], bytes)
                    self.assertIsInstance(result["visual"], bytes)


if __name__ == "__main__":
    unittest.main()
