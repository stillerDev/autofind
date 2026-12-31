from __future__ import annotations

import unittest

try:
    import afmask
except ImportError:
    afmask = None

def python_char_mask(text: str) -> int:
    mask = 0
    for ch in text.lower():
        if "a" <= ch <= "z":
            bit = ord(ch) - 97
        elif "0" <= ch <= "9":
            bit = 26 + ord(ch) - 48
        elif ch == "_":
            bit = 36
        elif ch == "-":
            bit = 37
        elif ch == ".":
            bit = 38
        elif ch in "/\\":
            bit = 39
        elif ch == " ":
            bit = 40
        else:
            bit = 41 + ord(ch) % 21
        mask |= 1 << (bit % 63)
    return mask


@unittest.skipIf(afmask is None, "Rust extension is not built")
class RustCharMaskTests(unittest.TestCase):
    def test_unicode_scalar_range_matches_python(self):
        text = "".join(
            chr(codepoint)
            for codepoint in range(0x110000)
            if not 0xD800 <= codepoint <= 0xDFFF
        )
        self.assertEqual(afmask.char_mask_lowered(text.lower()), python_char_mask(text))

    def test_common_path_characters_match_python(self):
        for text in (
            "README.md",
            "C:\\Users\\Иван\\Документы\\План 2026.txt",
            "İstanbul Straße 𝒜/数据_42",
            "",
        ):
            with self.subTest(text=text):
                self.assertEqual(afmask.char_mask_lowered(text.lower()), python_char_mask(text))


if __name__ == "__main__":
    unittest.main()
