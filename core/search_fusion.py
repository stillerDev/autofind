"""Pure reciprocal-rank fusion for already-ranked search channels."""

from __future__ import annotations

from collections.abc import Mapping, Sequence


def fuse_ranked_channels(
    ranked: Mapping[str, Sequence[int]],
    allowed_ids: set[int],
    weights: Mapping[str, float],
    k: int,
) -> tuple[dict[int, float], dict[int, list[str]], float]:
    """Fuse channel ranks and return scores, channel membership, and normalizer.

    Rank positions advance only for candidates that survive ``allowed_ids``.
    The normalizer remains based on each non-empty source channel, matching
    the existing behavior even when filtering removes every candidate.
    """
    fused: dict[int, float] = {}
    matched_channels: dict[int, list[str]] = {}
    for name, files in ranked.items():
        if not files:
            continue
        weight = weights.get(name, 1.0)
        rank = 0
        for file_id in files:
            if file_id not in allowed_ids:
                continue
            membership = matched_channels.get(file_id)
            # Channels are processed one at a time, so the last recorded
            # channel is also the exact duplicate guard for this channel.
            # Reuse the membership already needed by the response instead
            # of building a separate set of up to the whole corpus.
            if membership is not None and membership[-1] == name:
                continue
            rank += 1
            contribution = weight / (k + rank)
            if membership is None:
                matched_channels[file_id] = [name]
                fused[file_id] = 0.0 + contribution
            else:
                membership.append(name)
                fused[file_id] = fused[file_id] + contribution

    max_rrf = sum(
        weights.get(name, 1.0) / (k + 1)
        for name, files in ranked.items()
        if files
    ) or 1.0
    return fused, matched_channels, max_rrf
