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


def prepare_name_bonus(text: str) -> tuple[str, tuple[str, ...]]:
    """Compile query-only name bonuses once for a ranked candidate pool."""
    needle = text.strip().lower()
    tokens = tuple(needle.split())
    if not (2 <= len(tokens) <= 6 and all(len(token) >= 2 for token in tokens)):
        tokens = ()
    return needle, tokens


def finalize_score(
    base: float,
    name: str,
    path: str,
    mtime: float,
    now: float,
    usage: tuple[int, float] = (0, 0.0),
    text: str = "",
    pinned: bool = False,
    *,
    prepared_name: tuple[str, tuple[str, ...]] | None = None,
) -> float:
    """Apply name, recency, pin, frecency and path-depth adjustments to RRF."""
    score = base
    lowered = name.lower()
    needle, tokens = prepare_name_bonus(text) if prepared_name is None else prepared_name
    if needle:
        if needle in lowered:
            score += NAME_SUBSTRING_BONUS
        if lowered.startswith(needle):
            score += NAME_PREFIX_BONUS
        if tokens:
            all_in_name = True
            for token in tokens:
                if token not in lowered:
                    all_in_name = False
                    break
            if all_in_name:
                score += NAME_TOKENS_BONUS
            else:
                lowered_path = path.lower()
                for word in tokens:
                    if word not in lowered and word not in lowered_path:
                        break
                else:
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
