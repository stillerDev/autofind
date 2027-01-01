"""The faster text classifier preserves every C0 threshold and Unicode behavior."""
from __future__ import annotations

from random import Random

from core.extract.plain import _looks_like_text, extract_plain_bytes


def _reference(text):
    sample = text[:4096]
    return not sample or sum(1 for c in sample if ord(c) < 32 and c not in "\n\r\t") / len(sample) < .02


def test_control_classification_is_exact_across_boundary_and_unicode():
    rng = Random(42)
    candidates = ["", "hello\nworld\r\t", "\x7f\x85\u200b" * 50, "\u0410\u0411\u0412" * 1400]
    for code in range(32):
        for count in (1, 2, 3, 80, 81, 82):
            candidates.append(chr(code) * count + "A" * (4096 - count))
            candidates.append(chr(code) * count + "A" * 98)
    for _ in range(200):
        alphabet = "text\n\r\t\u0410\u4e00\x7f" + "".join(chr(n) for n in range(32))
        candidates.append("".join(rng.choices(alphabet, k=rng.randrange(0, 5000))))
    candidates.extend(["A" * 4096 + "\x01" * 100, "\x01" * 4096 + "A" * 100])
    assert all(_looks_like_text(value) == _reference(value) for value in candidates)


def test_plain_decoder_preserves_bom_code_pages_and_binary_rules():
    assert extract_plain_bytes("\u041f\u0440\u0438\u0432\u0435\u0442".encode("cp1251")) == "\u041f\u0440\u0438\u0432\u0435\u0442"
    assert extract_plain_bytes("sample".encode("utf-16")).endswith("sample")
    assert extract_plain_bytes(b"abc\x00def") == ""
    assert extract_plain_bytes(b"line\r\nnext\tword") == "line\r\nnext\tword"



def test_utf16_bom_is_encoding_marker_not_indexed_text():
    source = "def first():\n    return 'sample'\n"
    for bom, encoding in ((b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
        data = bom + source.encode(encoding)
        assert extract_plain_bytes(data) == source
        # The encoding marker should not remove a deliberate following FEFF.
        assert extract_plain_bytes(bom + ("\ufeff" + source).encode(encoding)) == "\ufeff" + source
