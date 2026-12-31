"""Prepared query bonuses preserve the exact original floating score."""

import math
import random
import struct

from core import search_ranking as r


def _original(base, name, path, mtime, now, usage, text, pinned):
    score = base
    lowered = name.lower()
    needle = text.strip().lower()
    if needle:
        if needle in lowered:
            score += r.NAME_SUBSTRING_BONUS
        if lowered.startswith(needle):
            score += r.NAME_PREFIX_BONUS
        tokens = needle.split()
        if 2 <= len(tokens) <= 6 and all(len(token) >= 2 for token in tokens):
            if all(token in lowered for token in tokens):
                score += r.NAME_TOKENS_BONUS
            elif all(token in lowered or token in path.lower() for token in tokens):
                score += r.NAME_TOKENS_PATH_BONUS
    age = max(now - mtime, 0.0) / 86400.0
    score += r.RECENCY_WEIGHT * math.exp(-age / r.RECENCY_TAU_DAYS)
    if pinned:
        score += r.PIN_BONUS
    opens, last_open = usage
    if opens > 0:
        last_days = max(now - last_open, 0.0) / 86400.0
        score += r.FRECENCY_WEIGHT * math.log1p(opens) * math.exp(-last_days / r.FRECENCY_TAU_DAYS)
    depth = path.count("\\") + path.count("/")
    score -= r.DEPTH_PENALTY * min(depth / r.DEPTH_SATURATION, 1.0)
    return max(score, 0.0)


def test_prepared_score_bit_exact_across_query_and_metadata_variants():
    rng = random.Random(127)
    words = ["invoice", "project", "report", "A", "B", "İstanbul", "ΟΣ", "отчет",
             "ПРОЕКТ", "ß", "version", "猫", "x", "foo", "BAR", "a\x00b", "é"]
    queries = ["", " ", "invoice", "Invoice Project", "invoice invoice",
               "  отчет\tПРОЕКТ ", "A B", "İstanbul ΟΣ", "foo BAR", "a\x00b",
               "a b c d e f g", "one two three four five six", "ß 猫"]
    for _ in range(25000):
        text = rng.choice(queries) if rng.random() < 0.5 else " ".join(
            rng.choices(words, k=rng.randrange(0, 9))
        )
        name = rng.choice([" ", "_", "-", ""]).join(rng.choices(words, k=rng.randrange(0, 10)))
        path = rng.choice(["/", "\\", "/\\"]).join(rng.choices([*words, name], k=rng.randrange(0, 30)))
        base = rng.uniform(-0.2, 1.5)
        now = 1800000000.0
        mtime = now - rng.uniform(-100000, 90000000)
        usage = (rng.randrange(-1, 200), now - rng.uniform(-1000, 80000000))
        pinned = rng.choice([False, True])
        args = (base, name, path, mtime, now, usage, text, pinned)
        expected = struct.pack("d", _original(*args))
        assert struct.pack("d", r.finalize_score(*args)) == expected
        assert struct.pack("d", r.finalize_score(*args, prepared_name=r.prepare_name_bonus(text))) == expected
