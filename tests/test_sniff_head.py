"""Fast prefix classification matches the original decoder/count policy."""
import random

from core.extract.plain import extract_plain_bytes
from core.scanner import _sniff_head, kind_for


def original(head):
    if not head:
        return False
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return True
    if b"\x00" in head:
        return False
    text = extract_plain_bytes(head)
    if not text:
        return False
    sample = text[:1024]
    controls = sum(1 for ch in sample if ord(ch) < 32 and ch not in "\n\r\t")
    return controls / len(sample) < 0.04


def test_exact_threshold_binary_markers_and_bom():
    fixtures = [b"", b"\x00", b"\xff\xfe\x00", b"\xfe\xff\x00", b"PK\x03\x04" + b"a" * 100, b"%PDF-1.6" + b"a" * 100, b"\xff\xd8\xff" + b"a" * 100, b"\xef\xbb\xbf" + b"a" * 100]
    # The scanner's first-1024 threshold differs from the decoder's 4096
    # threshold, so a concentration of C0 controls at the beginning matters.
    for count in (0, 1, 20, 39, 40, 41, 42, 100):
        fixtures.append(b"\x01" * count + b"a" * (1024 - count) + b"b" * 3000)
        fixtures.append(b"\x01" * count + b"a" * (1024 - count) + "\u041f\u0440\u0438\u0432\u0435\u0442".encode("utf-8"))
    fixtures.extend([b"sample\r\n\t" * 400, b"a" * 1024 + b"\x00", b"a" * 1023 + b"\xc3\xa9", b"a" * 1024 + b"\xc3\xa9", b"a" * 1024 + b"\xff"])
    for data in fixtures:
        assert _sniff_head(data) == original(data), data[:32]


def test_randomized_ascii_and_non_ascii_prefix_parity():
    rng = random.Random(127)
    for _ in range(2500):
        size = rng.choice((1, 16, 99, 1023, 1024, 1025, 2048, 4096))
        # Avoid trivial NUL rejections, exercise invalid UTF8 and encoding
        # fallbacks with heavily varying control-character density.
        alphabet = rng.choice((list(range(1, 128)), [*range(32, 127), 1, 9, 10, 13], list(range(1, 256)), [*range(32, 256), 9, 10, 13]))
        head = bytes(rng.choices(alphabet, k=size))
        assert _sniff_head(head) == original(head)
    for encoding in ("utf-8", "utf-8-sig", "cp1251", "koi8-r", "latin-1"):
        message = "text \u041f\u0440\u0438\u0432\u0435\u0442" if encoding != "latin-1" else "text caf\u00e9"
        payload = (message * 100).encode(encoding)
        for prefix in (b"", b"a" * 1023, b"a" * 1024, b"\x01" * 40 + b"a" * 984):
            assert _sniff_head(prefix + payload) == original(prefix + payload)


def test_unknown_kind_uses_sniff_but_media_stays_name_only(tmp_path):
    text = tmp_path / "README"
    text.write_bytes(b"ASCII prefix " * 100 + "\u041f\u0440\u0438\u0432\u0435\u0442".encode())
    binary = tmp_path / "payload.unknown"
    binary.write_bytes(b"%PDF-1.7" + b"a" * 100)
    media = tmp_path / "audio.mp3"
    media.write_bytes(text.read_bytes())
    assert kind_for(text) == "text"
    assert kind_for(binary) == "other"
    assert kind_for(media) == "other"
