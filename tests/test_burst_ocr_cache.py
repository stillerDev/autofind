"""Burst OCR acceleration preserves overlap and chronological anchor ordering."""
import random
from types import SimpleNamespace
from unittest.mock import patch

from core import group


def _describe(groups):
    return [(g.representative.file_id, [h.file_id for h in g.members], g.reason)
            for g in groups]


def test_burst_anchor_cache_preserves_grouping_order_and_reasons():
    rng = random.Random(44)
    hits = []
    hashes = {}
    bases = [rng.getrandbits(63) for _ in range(10)]
    for i in range(1500):
        name = f"screen-{i % 300}.png"
        snippets = ["", " \\n\\t ", "Invoice alpha beta", "invoice alpha beta gamma",
                    f"invoice unique {i} word{i}", "\u041e\u0442\u0447\u0435\u0442 \u043e\u0431 \u043e\u043f\u043b\u0430\u0442\u0435",
                    "long " * 120 + str(i)]
        hit = SimpleNamespace(
            file_id=i + 1, name=name, path=f"C:/folder{i % 3}/{name}",
            kind="image", phash=bases[i % 10] ^ (1 << (i % 63)),
            width=1280 if i % 11 else 320, height=720,
            mtime=rng.randrange(2000), snippet=snippets[i % len(snippets)],
        )
        hits.append(hit)
        if i % 7 == 0:
            hashes[i+1] = f"hash{i % 35}"
    original = group._match_burst

    def baseline(hit, bucket, ocr_words=None):
        return original(hit, bucket, None)

    with patch.object(group, "_match_burst", baseline):
        expected = group.group_hits(hits, hashes=hashes)
    assert _describe(group.group_hits(hits, hashes=hashes)) == _describe(expected)


def test_ocr_overlap_matches_legacy_union_and_cache_is_bounded():
    rng = random.Random(45)
    words = ["alpha", "BETA", "beta", "\u041e\u0442\u0447\u0435\u0442", "\u03a3", " ", "\t", "word"]
    for _ in range(1000):
        left = " ".join(rng.choices(words, k=rng.randrange(20)))
        right = " ".join(rng.choices(words, k=rng.randrange(20)))
        a, b = set(left.lower().split()), set(right.lower().split())
        expected = len(a & b) / len(a | b) if a or b else 1.0
        assert group.ocr_overlap(left, right) == expected
    cache = {}
    for i in range(2000):
        group._burst_words(f"short text {i}", cache)
    assert len(cache) == 1024
    long_text = "long " * 200
    assert group._burst_words(long_text, cache) == {"long"}
    assert long_text not in cache
