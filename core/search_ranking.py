"""Final search scoring and stable sort policies."""

from __future__ import annotations

import math

# Additive bonuses on the normalized RRF score.
NAME_SUBSTRING_BONUS = 0.20
NAME_PREFIX_BONUS = 0.15
NAME_TOKENS_BONUS = 0.24
NAME_TOKENS_PATH_BONUS = 0.18
RECENCY_WEIGHT = 0.10
RECENCY_TAU_DAYS = 7.0
FRECENCY_WEIGHT = 0.08
FRECENCY_TAU_DAYS = 14.0
PIN_BONUS = 0.12
DEPTH_PENALTY = 0.10
DEPTH_SATURATION = 20


def finalize_score(
    base: float,
    name: str,
    path: str,
    mtime: float,
    now: float,
    usage: tuple[int, float] = (0, 0.0),
    text: str = "",
    pinned: bool = False,
) -> float:
    """Apply name, recency, pin, frecency and path-depth adjustments to RRF."""
    score = base
    lowered = name.lower()
    needle = text.strip().lower()
    if needle:
        if needle in lowered:
            score += NAME_SUBSTRING_BONUS
        if lowered.startswith(needle):
            score += NAME_PREFIX_BONUS
        tokens = needle.split()
        if 2 <= len(tokens) <= 6 and all(len(token) >= 2 for token in tokens):
            if all(token in lowered for token in tokens):
                score += NAME_TOKENS_BONUS
            elif all(token in lowered or token in path.lower() for token in tokens):
                score += NAME_TOKENS_PATH_BONUS

    age_days = max(now - mtime, 0.0) / 86400.0
    score += RECENCY_WEIGHT * math.exp(-age_days / RECENCY_TAU_DAYS)

    if pinned:
        score += PIN_BONUS

    opens, last_open = usage
    if opens > 0:
        last_days = max(now - last_open, 0.0) / 86400.0
        score += FRECENCY_WEIGHT * math.log1p(opens) * math.exp(-last_days / FRECENCY_TAU_DAYS)

    depth = path.count("\\") + path.count("/")
    score -= DEPTH_PENALTY * min(depth / DEPTH_SATURATION, 1.0)
    return max(score, 0.0)


def order_key(sort: str):
    """Return the existing deterministic sort key for a hit ordering."""
    if sort == "newest":
        return lambda hit: (-hit.mtime, hit.path)
    if sort == "oldest":
        return lambda hit: (hit.mtime, hit.path)
    if sort == "largest":
        return lambda hit: (-hit.size, hit.path)
    if sort == "name":
        return lambda hit: (hit.name.lower(), hit.path)
    return lambda hit: (-hit.score, hit.path)
