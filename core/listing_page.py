"""Lightweight grouping anchors for already-ranked listing positions."""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar, cast

from .group import Group, group_hits
from .nameindex import NameIndex


@dataclass(slots=True)
class ListingSelection:
    """Bounded raw sorted positions, not a fully materialized Hit list."""

    index: NameIndex
    positions: Sequence[int]
    matched_total: int
    skipped: int


@dataclass(slots=True)
class _ListingAnchor:
    """Only fields consumed by the canonical version/copy/burst grouping."""

    position: int
    file_id: int
    path: str
    name: str
    kind: str
    mtime: float
    width: int = 0
    height: int = 0
    phash: int = 0
    snippet: ClassVar[str] = ""


def group_with_hashes(store, prefix: Sequence) -> list[Group]:
    # Only repeated names can collapse as copies; preserve original order and
    # hash just those candidates, not every file in the grouping window.
    lower_names = [hit.name.lower() for hit in prefix]
    repeated_names = Counter(lower_names)
    copy_candidates = [
        hit.file_id for hit, name in zip(prefix, lower_names) if repeated_names[name] > 1
    ]
    return group_hits(prefix, hashes=store.sha256_for(copy_candidates))


def select_visible(
    store, selection: ListingSelection, window: int, offset: int, limit: int,
) -> tuple[list[tuple[int, Group | None]], int, dict[int, tuple[int, int, int]]]:
    """Group only raw anchors; return page positions with group descriptors.

    The caller can hydrate visible rows once, including usage and pins. Image
    metadata used by grouping is returned to avoid another lookup for those
    same representatives (including anchors without an image row).
    """
    index = selection.index
    prefix = []
    for p in selection.positions[:window]:
        position = int(p)
        kind = index.kind(position)
        prefix.append(_ListingAnchor(
            position, int(index.ids[position]), index.path(position),
            index.name(position), kind, float(index.mtimes[position]) if kind == "image" else 0.0,
        ))
    images = [row for row in prefix if row.kind == "image"]
    meta = store.image_meta(row.file_id for row in images) if images else {}
    for row in images:
        row.width, row.height, row.phash = meta.setdefault(row.file_id, (0, 0, 0))

    grouped = group_with_hashes(store, prefix)
    rows: list[tuple[int, Group | None]] = [
        (cast(_ListingAnchor, item.representative).position, item) for item in grouped
    ]
    rows.extend((int(position), None) for position in selection.positions[window:])
    return rows[offset:offset + limit], len(prefix) - len(grouped), meta
