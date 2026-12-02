"""Every text-bearing extension should be indexed; audio/video never are."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.extract import extract_text
from core.scanner import kind_for


class ExtensionCoverageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_unknown_extension_with_text_is_indexed(self):
        for name in ("notes.zzz", "config.foobar", "LICENSE", "data.xyzq"):
            with self.subTest(name=name):
                path = self.root / name
                path.write_text("alpha beta gamma\nsecond line\n", encoding="utf-8")
                self.assertEqual(kind_for(path), "text")
                self.assertIn("alpha beta", extract_text(path, kind_for(path)))

    def test_audio_and_video_are_excluded(self):
        for name in ("song.mp3", "clip.wav", "movie.mp4", "voice.flac"):
            with self.subTest(name=name):
                path = self.root / name
                path.write_text("RIFF WAVE fmt ASCII metadata\n", encoding="utf-8")
                self.assertEqual(kind_for(path), "other")
                self.assertEqual(extract_text(path, kind_for(path)), "")

    def test_known_kinds_keep_their_extractors(self):
        code = self.root / "main.rs"
        code.write_text("fn main() {}", encoding="utf-8")
        self.assertEqual(kind_for(code), "code")
        image = self.root / "shot.png"
        image.write_bytes(b"not really a png")
        self.assertEqual(kind_for(image), "image")


class ExtensionKindOwnershipTests(unittest.TestCase):
    """One extension, one kind — decided by the data, not by declaration order.

    The kind tables are merged into `KIND_BY_EXT` with dict unpacking, so an
    extension listed in two tables silently takes whichever line comes last.
    That made the answer depend on the order of two lines in scanner.py, and
    four extensions were listed twice inside one table, which is how the
    overlap went unnoticed. These pin the invariant instead of the order.
    """

    TABLES = ("TEXT_EXT", "CODE_EXT", "IMAGE_EXT", "ARCHIVE_EXT", "EMAIL_EXT", "DOC_EXT")

    def test_no_extension_is_claimed_by_two_tables(self):
        from core import scanner

        owner: dict[str, str] = {}
        clashes: list[str] = []
        for name in self.TABLES:
            for ext in getattr(scanner, name):
                if ext in owner:
                    clashes.append(f"{ext}: {owner[ext]} and {name}")
                owner[ext] = name
        self.assertEqual(clashes, [], "an extension belongs to one kind table")

    def test_every_tabulated_extension_has_a_kind(self):
        from core import scanner

        for name in self.TABLES:
            for ext in getattr(scanner, name):
                with self.subTest(ext=ext, table=name):
                    self.assertIn(ext, scanner.KIND_BY_EXT)

    def test_overlapping_families_keep_the_meaning_the_index_had(self):
        # These were the silently-overlapping ones; each must still land on the
        # kind it had, or the extractor and the filter chips change with it.
        from core.scanner import kind_for

        for ext in (".f90", ".f95", ".for", ".inl", ".glslfx", ".hlsli", ".fx",
                    ".usda", ".rpy", ".hcl", ".gradle", ".mk"):
            with self.subTest(ext=ext):
                self.assertEqual(kind_for("x" + ext), "code")


if __name__ == "__main__":
    unittest.main()
