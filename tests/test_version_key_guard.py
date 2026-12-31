"""Version-key guard must not merge or split any former filename group."""

import random
import string

from core import group


def _canonical(name):
    base = group.stem(name).strip().lower()
    cleaned = base
    for _ in range(3):
        stripped = group._VERSION_SUFFIXES.sub("", cleaned).strip()
        if stripped == cleaned:
            break
        cleaned = stripped
    cleaned = group._GENERIC.sub(" ", cleaned)
    cleaned = " ".join(cleaned.replace("_", " ").replace(".", " ").replace("-", " ").split())
    return cleaned or base


def test_ascii_version_fast_path_matches_original():
    rng = random.Random(127)
    roots = [
        "", "final", "copy", "version", "v", "report", "invoice project",
        "C:/A/archive", r"C:\folder\invoice", "v.3", "x0000",
        "\u043e\u0442\u0447\u0435\u0442", "\u0130", "\u017f", "\u212a",
        "abc\x00xyz", "x\r\n", "a\x0b", "x\u00a0",
    ]
    suffixes = [
        "", " (1)", "_[999]", "(9999)", "[9999]", "v1", "VER_23", ".Version-123",
        "v1234", " copy (12345)", "(copy)", "final", "draft", "WIP", "new",
        "2024-01-03", "2024.01_03", "20240103", "00000000001", "12345",
        "-20", "-00000", "x12345678", "final_v2 (1)", "\u043a\u043e\u043f\u0438\u044f",
        "\u0432\u0435\u0440_3", "\u0438\u0442\u043e\u0433\u043e\u0432\u044b\u0439",
        "\u043d\u043e\u0432\u044b\u0439", "\u0447\u0435\u0440\u043d\u043e\u0432\u0438\u043a",
        " copy ", "\u2003final", "new\n", "DRAFT",
    ]
    names = [root + suffix + ".txt" for root in roots for suffix in suffixes]
    chars = string.ascii_letters + string.digits + "._- ()[]\r\n\t\x00"
    chars += "\u0130\u0131\u017f\u212a\u0432\u0438\u044f\u00a0"
    for _ in range(20000):
        root = "".join(rng.choices(chars, k=rng.randrange(0, 60)))
        tail = "".join(rng.choices(suffixes, k=rng.randrange(1, 4)))
        names.append(root + tail + rng.choice([".txt", ".pdf", "", ".tar.gz"]))
    try:
        for name in names:
            assert group.version_key(name) == _canonical(name), repr(name)
    finally:
        group.version_key.cache_clear()
