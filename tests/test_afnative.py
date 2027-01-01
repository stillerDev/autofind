"""Equivalence tests for the optional CPython hot-path extension.

The module is built by `python native/build_native.py`. It is optional, so the
tests skip cleanly on machines without a compiler or without the `.pyd`.
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.extract.plain import extract_plain_bytes

try:
    _HAS_NATIVE = importlib.util.find_spec("afnative") is not None
except Exception:
    _HAS_NATIVE = False


@unittest.skipUnless(_HAS_NATIVE, "optional afnative extension is not built")
class NativeTextTests(unittest.TestCase):
    def _check(self, data: bytes, cap: int = 20 * 1024 * 1024) -> None:
        import afnative

        readers = [afnative.read_text_digest]
        win32 = getattr(afnative, "read_text_digest_win32", None)
        if win32 is not None:
            readers.append(win32)

        prefix = data[:cap]
        expected_digest = hashlib.sha256(prefix).digest()
        expected_text = extract_plain_bytes(prefix)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.txt"
            path.write_bytes(data)
            for read in readers:
                with self.subTest(reader=read.__name__):
                    text, digest = read(str(path), cap)
                    self.assertEqual(digest, expected_digest)
                    self.assertEqual(text or "", expected_text)

    def test_utf8(self):
        self._check("hello мир\n".encode())

    def test_utf8_bom(self):
        self._check(b"\xef\xbb\xbf" + "BOM текст".encode())

    def test_utf16_bom_before_binary_gate(self):
        for bom, encoding in ((b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
            for source in ("", "def first():\n    return 'sample'\n", "\ufeffsample \u041f\u0440\u0438\u0432\u0435\u0442"):
                data = bom + source.encode(encoding)
                self._check(data)
                if len(data) > 2:
                    self._check(data, cap=len(data) - 1)

    def test_utf16_document_is_searchable_with_native_reader(self):
        from core.config import IndexConfig
        from core.embed import HashingEmbedder
        from core.indexer import run_index
        from core.search import search_page
        from core.store import Store

        source = "Ordinary fixture document with unique needletext and sample words."
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            root = home / "corpus"
            root.mkdir()
            path = root / "notes.txt"
            path.write_bytes(source.encode("utf-16"))
            embedder = HashingEmbedder()
            with Store(home / "index.db", embedder.name, embedder.dim) as store:
                run_index([root], IndexConfig(home=home / "profile"), store, embedder)
                fid = int(store.get_file(str(path))["id"])
                self.assertEqual(store.file_text(fid), source)
                page = search_page(store, embedder, "content:needletext")
                self.assertEqual([hit.file_id for hit in page.hits], [fid])

    def test_cp1251(self):
        self._check("привет мир".encode("cp1251"))

    def test_koi8_r(self):
        self._check("привет мир".encode("koi8-r"))

    def test_latin1(self):
        self._check("café naïve".encode("latin-1"))

    def test_binary(self):
        self._check(b"\x00\x01\x02binary")

    def test_control_heavy(self):
        self._check(bytes(range(1, 40)) * 200)

    def test_empty(self):
        self._check(b"")

    def test_large_text_uses_second_read(self):
        self._check(("line\n" * 400_000).encode("utf-8"))

    def test_cap_truncates_bytes(self):
        self._check(("abcdefghij" * 20).encode("utf-8"), cap=37)

    def test_read_boundaries_around_small_buffer_and_chunk_limit(self):
        for size in (0, 1, 4095, 4096, 4097, 8192, 1_048_575, 1_048_576, 1_048_577):
            data = (b"sample line\n" * ((size // 12) + 1))[:size]
            for cap in sorted({0, max(0, size - 1), size, size + 1, 20 * 1024 * 1024}):
                with self.subTest(size=size, cap=cap):
                    self._check(data, cap=cap)

    def test_small_document_is_not_truncated_with_large_configured_cap(self):
        self._check(b"x" * (4096 + 17), cap=1024 * 1024 * 1024)

    def test_fast_sha_boundaries_and_prefix_cap(self):
        for size in (65535, 65536, 65537, 131073):
            data = (b"sample data\n" * ((size // 12) + 1))[:size]
            for cap in (size - 1, size, size + 1):
                self._check(data, cap=cap)

    def test_large_digest_falls_back_without_openssl_module(self):
        data = b"fallback digest sample\n" * 6000
        with patch.dict(sys.modules, {"_hashlib": None}):
            self._check(data)
            self._check(data, cap=65537)

    def test_large_digest_falls_back_on_backend_error(self):
        try:
            import _hashlib
        except ImportError:
            self.skipTest("optional OpenSSL backend is not available")

        with patch.object(_hashlib, "openssl_sha256", side_effect=RuntimeError("synthetic SHA provider failure")):
            self._check(b"fallback backend error\n" * 6000)

    def test_large_digest_does_not_swallow_interrupt(self):
        try:
            import _hashlib
        except ImportError:
            self.skipTest("optional OpenSSL backend is not available")
        import afnative

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "large.txt"
            path.write_bytes(b"interrupt sample\n" * 6000)
            with patch.object(_hashlib, "openssl_sha256", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    afnative.read_text_digest(str(path), 20 * 1024 * 1024)

    def test_optional_decode_hints_match_or_omit_without_changing_digest(self):
        import afnative

        if not getattr(afnative, "READ_HINTS", 0):
            self.skipTest("older optional extension lacks decode hints")
        data = ("invoice sample " * 10000 + chr(0x1f642)).encode("utf-8")
        readers = [afnative.read_text_digest]
        if hasattr(afnative, "read_text_digest_win32"):
            readers.append(afnative.read_text_digest_win32)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.txt"
            path.write_bytes(data)
            for read in readers:
                for cap in (0, 37, 65537, len(data)):
                    prefix = data[:cap]
                    digest = hashlib.sha256(prefix).digest()
                    with self.subTest(reader=read.__name__, cap=cap):
                        self.assertEqual(read(str(path), cap, digest), (None, digest))
                        self.assertEqual(read(str(path), cap, None, True), (None, digest))
                        text, actual = read(str(path), cap, bytes(32))
                        self.assertEqual(text or "", extract_plain_bytes(prefix))
                        self.assertEqual(actual, digest)
                with self.assertRaises(ValueError):
                    read(str(path), len(data), b"wrong length")

    def test_large_multibyte_document_crosses_read_chunk_boundary(self):
        data = ("Привет 日本語 invoice\n" * 100_000).encode("utf-8")
        self._check(data)
        self._check(data, cap=1_048_579)


if __name__ == "__main__":
    unittest.main()
