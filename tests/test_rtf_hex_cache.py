"""Repeated single-byte RTF escapes decode exactly under each codepage."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from core.extract import office


@pytest.mark.parametrize("codepage", sorted(office._RTF_SINGLE_BYTE_CACHE))
def test_all_hex_spellings_and_replacements(codepage):
    codec = f"cp{codepage}"
    digits = "0123456789abcdefABCDEF"
    text = " ".join("\\'" + a + b for a in digits for b in digits) * 2
    expected = office._RTF_HEX.sub(
        lambda m: bytes([int(m.group(1), 16)]).decode(codec, errors="replace"), text
    )
    assert office._RTF_HEX.sub(office._rtf_hex_decoder(codepage, codec), text) == expected


def test_actual_rtf_cache_scope_and_tiled_substitution(tmp_path):
    path = tmp_path / "sample.rtf"
    def legacy(codepage, codec):
        return lambda m: bytes([int(m.group(1), 16)]).decode(codec, errors="replace")
    outputs = []
    for codepage in (1251, 1252):
        raw = (r"{\rtf1\ansi\ansicpg" + str(codepage) + " "
               + (r"\'e0\'E1\'e2 sample \par" + "\n") * 200 + "}")
        path.write_text(raw, encoding="ascii")
        with patch.object(office, "_RTF_SUB_MIN_CHARS", 64), patch.object(office, "_RTF_SUB_TILE", 128):
            with patch.object(office, "_rtf_hex_decoder", legacy):
                expected = office.extract_rtf(path)
            actual = office.extract_rtf(path)
        assert actual == expected
        outputs.append(actual)
    assert outputs[0] != outputs[1]


def test_unlisted_codec_keeps_single_byte_callback():
    text = r"\'80 \'a1 \'ff"
    expected = office._RTF_HEX.sub(
        lambda m: bytes([int(m.group(1), 16)]).decode("cp775", errors="replace"), text
    )
    assert office._RTF_HEX.sub(office._rtf_hex_decoder(775, "cp775"), text) == expected
