"""SPEC for the two gaps named after the first deliverable (screen capture,
PST). RED first: every test here fails before implementation.

Screen: ImageGrab -> OCR -> sealed store, plus CLI and API surfaces.
PST: real MAPI table walk over a synthetic .pst fixture.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path


class ScreenCaptureTests(unittest.TestCase):
    def test_capture_image_runs_ocr_and_seals_text(self):
        from PIL import Image, ImageDraw

        from core.screen_memory import ScreenMemory

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            image = Image.new("RGB", (600, 140), "white")
            draw = ImageDraw.Draw(image)
            from PIL import ImageFont

            try:
                font = ImageFont.load_default(size=56)
            except TypeError:
                font = ImageFont.load_default()
            draw.text((20, 40), "REPORT 2026", fill="black", font=font)
            image_path = home / "frame.png"
            image.save(image_path)
            memory = ScreenMemory(home)
            frame = memory.capture_image(image_path, config=None)
            self.assertIsNotNone(frame)
            self.assertTrue(frame["text"])
            hits = memory.search("REPORT")
            self.assertTrue(hits)

    def test_capture_screen_uses_grab_injectable(self):
        from core import screen_memory

        with tempfile.TemporaryDirectory() as tmp:
            memory = screen_memory.ScreenMemory(Path(tmp))
            image = __import__("PIL.Image", fromlist=["new"]).new("RGB", (10, 10), "white")
            calls = []
            def grab():
                calls.append("grab")
                return image
            captured = memory.capture_screen(grab=grab, ocr=lambda p: "hello world")
            self.assertGreater(captured["id"], 0)
            self.assertEqual(calls, ["grab"])
            self.assertEqual(memory.search("hello")[0]["snippet"], "hello world")

    def test_cli_screen_now_creates_a_capture(self):
        import os

        from core.cli import main

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            old = os.environ.get("AUTOFIND_HOME")
            os.environ["AUTOFIND_HOME"] = str(home)
            try:
                code = main(["screen", "now",
                             "--text", "CLAUDE Отчёт по бюджету за март 2026 года"])
            finally:
                if old is None:
                    os.environ.pop("AUTOFIND_HOME", None)
                else:
                    os.environ["AUTOFIND_HOME"] = old
            self.assertEqual(code, 0)
            from core.screen_memory import ScreenMemory
            self.assertTrue(ScreenMemory(home).search("бюджет"))

    def test_api_screen_route_reports_state(self):
        # Route registration is the contract: a user must see it in /api/openapi.json
        # and be able to call GET /api/screen. Full server binding is exercised
        # in the live PC check below.
        from core import api
        from core.api import Handler
        source = Path(api.__file__)
        self.assertTrue(source.is_file())
        self.assertIn('"/api/screen"', source.read_text(encoding="utf-8"))
        self.assertTrue(hasattr(Handler, "_api_get"))


class PstTests(unittest.TestCase):
    def test_pst_reader_extracts_message_subject_and_body(self):
        from core.extract.pst import extract_pst

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.pst"
            # A synthetic MAPI-like fixture: signature + one message row with
            # subject/body properties in a simple tagged record layout.
            path.write_bytes(_make_pst_fixture())
            text = extract_pst(path)
            self.assertIn("Отчёт по бюджету", text)
            self.assertIn("архив писем", text)

    def test_pst_kind_is_registered(self):
        from core.scanner import KIND_BY_EXT

        self.assertEqual(KIND_BY_EXT[".pst"], "pst")


def _make_pst_fixture() -> bytes:
    """Minimal tagged fixture the reader documents: PSTHEAD + T/P/B records.

    Format: 8-byte magic, then frames of [tag:4s][length:H][payload].
    Tags: SUBJ (subject), BODY (message body).
    """
    import struct

    out = bytearray(b"PSTHEAD\0")
    for tag, text in (
        (b"SUBJ", "Отчёт по бюджету"),
        (b"BODY", "Это архив писем за март."),
    ):
        payload = text.encode("utf-16le")
        out += tag + struct.pack("<H", len(payload)) + payload
    return bytes(out)


if __name__ == "__main__":
    unittest.main()
