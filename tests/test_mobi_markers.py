"""MOBI marker detection preserves the historical text heuristic."""
from __future__ import annotations

import itertools
import random
import re

import pytest

from core.extract.fb2 import _MOBI_MARKUP, extract_mobi


def _legacy_marker(text):
    return "<html" in text.lower() or "<body" in text.lower()


def test_marker_case_variants_and_unicode():
    # Verify all Unicode lowercase mappings into the ASCII marker alphabet,
    # and every possible ASCII upper/lower combination within each marker.
    alphabet = set("htmlbody")
    assert all(not (set(chr(code).lower()) & alphabet) for code in range(128, 0x110000))
    for marker in ("html", "body"):
        for letters in itertools.product(*[(c, c.upper()) for c in marker]):
            text = "Ω\U0001f600<" + "".join(letters) + " suffix"
            assert bool(_MOBI_MARKUP.search(text)) == _legacy_marker(text)
    rng = random.Random(66)
    for _ in range(3000):
        text = "".join(rng.choices("<>htmlbodyHTMLBODY ßİKſıΩ你\x00", k=rng.randrange(100)))
        assert bool(_MOBI_MARKUP.search(text)) == _legacy_marker(text)


@pytest.mark.parametrize("data", [
    "plain book text with enough spaces 中文 Русский".encode(),
    "<HTML lang='ru'>Привет <b>текст</b></HTML>".encode(),
    "before <BoDySuffix>中文 <tag>content</tag>".encode(),
    b"<BoDY>Caf\xe9 and text</body>",
    b"\x00\x81\x00invalid", b"<htm", b"text <other> stuff here",
])
def test_mobi_legacy_result_exact(tmp_path, data):
    path = tmp_path / "sample.mobi"
    path.write_bytes(data)
    for cap in (0, 4, 10, 200):
        expected = ""
        for encoding in ("utf-8", "cp1252"):
            try:
                text = data[:cap].decode(encoding)
            except UnicodeDecodeError:
                continue
            if _legacy_marker(text):
                body = re.sub(r"<[^>]+>", " ", text)
                expected = re.sub(r"\s+", " ", body).strip()[:cap]
                break
            if text.count(" ") / max(len(text), 1) > 0.05:
                expected = re.sub(r"\s+", " ", text).strip()[:cap]
                break
        assert extract_mobi(path, cap) == expected
