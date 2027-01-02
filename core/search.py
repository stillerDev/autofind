"""Hybrid search: fuzzy names, BM25 and vectors fused with reciprocal rank fusion.

Three channels, one ranking:

* **fuzzy** — subsequence match over the file name ("rdme" finds README.md),
  prefiltered by a 64-bit character bloom so most of the corpus is rejected
  before the matcher runs.
* **bm25** — SQLite FTS5 over chunk text.
* **vector** — cosine over the chunk embedding matrix.

RRF needs no weight training, which is why the plan picks it for week 1. The
fusion score is normalised to `[0, 1]` before the bonuses from kensaku are
applied — exact/prefix name hits, smooth recency, frecency and a bounded depth
penalty — so an absolute term can never outrank a genuinely better match.

Results are per **file**, not per chunk: the same document matching three times
is one row with the best snippet. Filters are applied to the candidate pool
before fusion, so a restricted search still fills a page.
"""

from __future__ import annotations

import difflib
import os
import re
import sqlite3
import struct
import time
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from heapq import nsmallest
from itertools import chain
from sys import implementation
from typing import Any, cast
from unicodedata import unidata_version

from . import cjk, nameindex, search_plan
from .cjk import cjk_query_phrase
from .config import MAX_TEXT_FIELD_CHARS
from .group import Group, hamming
from .lazynp import np
from .listing_page import ListingSelection, group_with_hashes, select_visible

# Re-exported here: tests and older callers import it from core.search.
from .nameindex import subsequence_score  # noqa: F401
from .personal import expand_aliases
from .query import Hint, ParsedQuery, understand
from .search_candidates import (
    bm25_candidates,
    name_candidates,
    vector_candidates,
    visual_image_candidates,
)
from .search_fusion import fuse_ranked_channels
from .search_ranking import (
    DEPTH_PENALTY,  # noqa: F401 - compatibility re-export
    DEPTH_SATURATION,  # noqa: F401 - compatibility re-export
    FRECENCY_TAU_DAYS,  # noqa: F401 - compatibility re-export
    FRECENCY_WEIGHT,  # noqa: F401 - compatibility re-export
    NAME_PREFIX_BONUS,  # noqa: F401 - compatibility re-export
    NAME_SUBSTRING_BONUS,  # noqa: F401 - compatibility re-export
    NAME_TOKENS_BONUS,  # noqa: F401 - compatibility re-export
    NAME_TOKENS_PATH_BONUS,  # noqa: F401 - compatibility re-export
    PIN_BONUS,  # noqa: F401 - compatibility re-export
    RECENCY_TAU_DAYS,  # noqa: F401 - compatibility re-export
    RECENCY_WEIGHT,  # noqa: F401 - compatibility re-export
    finalize_score,
    prepare_name_bonus,
)
from .search_ranking import (
    order_key as _order_key,
)
from .store import Store, _regex_is_unsafe, basename

# Two channel workers for the life of the process. Building and tearing down a
# pool on every keystroke cost ~2 ms of a 16 ms warm 10k query and left threads
# dying; the futures below still join before the ranking continues.
_CHANNEL_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="af-chan")

RRF_K = 60
# Channel weights for the fusion. Equal weights are the textbook default, but
# they assume both channels are equally good. The vector weight is taken from
# the embedder itself (`rrf_weight`): a semantic model gets 1.0, the hashed
# fallback 0.3, because it largely duplicates BM25 and ranks worse. Measured
# with `autofind eval --ablate`; re-measure before trusting it on another corpus.
# `cjk` is a real lexical index (of bigrams), so it earns an equal share; `tri`
# is the deliberately fuzzy typo tier — kensaku damps its folded tier to ~0.55
# of the lexical weight for the same reason.
RRF_WEIGHTS = {"bm25": 1.0, "vector": 0.3, "fuzzy": 0.7, "cjk": 1.0, "tri": 0.55}
# Grouping is a display concern: it collapses versions and byte-identical
# copies so the visible rows are distinct. A filter-only query over 52k files
# used to group every row to render 12 (822 ms of version-key regexes and hash
# lookups). Group a fixed bounded prefix, independent of page offset/limit.
# Later rows pass through ungrouped. Growing that prefix across pages shifts
# previously seen positions and silently skips unrelated files.
GROUP_WINDOW = 512


def _grouping_window(offset: int, limit: int, count: int) -> int:
    return min(count, GROUP_WINDOW)
# The tokenization must agree with the index: FTS5's unicode61 splits on
# everything that is not alphanumeric, so an underscore (`readme_00001234`)
# is two tokens inside the index. `\w` keeps the underscore and turned the
# whole name into one quoted phrase that matched nothing — and because the
# strict and the OR forms then came out identical, the fallback never
# widened either. This is byte-for-byte the pattern from core/bm25.py.
TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
CJK_RE = cjk.CJK_RE
SNIPPET_WINDOW = 180

# "Similar images" needs more than a layout cosine. The 228-dim descriptor is
# non-negative, so every screenshot in a corpus scores ~0.9 against every other
# one: measured top-20 pairs sit at a median 0.90/23 bits, and unrelated pages
# reach 0.98/29 bits. A candidate is only similar when it is a near-duplicate
# by perceptual hash (<=8 of 63 bits — tighter than the burst budget because a
# burst has OCR to confirm the match) or when its cosine is essentially 1.0 (the
# same picture, re-rendered). Anything else is just "another screenshot" and is
# not shown at all. A simple dark-vs-light page pair lands at 10 bits, so 8 keeps
# the colour inversion out while genuine sprite siblings (0-8 bits) still pass.
SIMILAR_MAX_HAMMING = 8
SIMILAR_MIN_COSINE = 0.99

SORTS = ("best", "newest", "oldest", "largest", "name")
_NARROW_FALLBACK_MIN_ROWS = 8192


@dataclass(slots=True)
class Hit:
    """One file. `snippet` is the best chunk of that file, not a whole one."""

    file_id: int
    path: str
    kind: str
    score: float
    snippet: str
    name: str
    ord: int
    mtime: float
    size: int
    channels: tuple[str, ...] = field(default_factory=tuple)
    width: int = 0
    height: int = 0
    chunks: int = 1
    # 64-bit dHash, used to collapse screenshot bursts.
    phash: int = 0
    # Set by the grouping pass: how many rows this one stands for, and which.
    group_size: int = 1
    group_reason: str = ""
    group_members: tuple[int, ...] = ()
    # The personal layer: a pinned file wears a star in the UI, and a `sym:`
    # hit carries the definition it matched so the row can say which one.
    pinned: bool = False
    symbol: str = ""
    # Why-found reads these: a file opened twenty times is a stronger reason to
    # show it than a file matched by a single vector collision.
    opens: int = 0
    last_open: float = 0.0

    @property
    def is_image(self) -> bool:
        return self.kind == "image"


@dataclass(slots=True)
class ImageHit:
    image_id: int
    file_id: int
    path: str
    score: float
    width: int
    height: int
    ocr_text: str = ""

    @property
    def name(self) -> str:
        return self.path.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]


@dataclass(slots=True)
class SearchPage:
    """Everything one query returns: rows, counts, chips and the parsed form."""

    hits: list[Hit]
    total: int
    facets: dict[str, int]
    chips: list[dict]
    hints: list[dict]
    query: str
    mode: str
    sort: str
    offset: int
    limit: int
    approx: bool = False
    groups: int = 0
    collapsed: int = 0

    @property
    def next_offset(self) -> int | None:
        if self.offset + len(self.hits) >= self.total:
            return None
        return self.offset + len(self.hits)


class _ListingHits(list[Hit]):
    """Page prefix with grouping anchors, visible range and exact total."""

    def __init__(self, hits=(), matched_total: int | None = None, skipped: int = 0):
        super().__init__(hits)
        self.matched_total = len(self) if matched_total is None else matched_total
        self.skipped = skipped


class _BoundedRankHits(list[Hit]):
    """The full bounded candidate universe is safe to group consistently."""


def _listing_hits_for_positions(
    store, index, positions, matched_total: int, skip: tuple[int, int] | None = None,
) -> _ListingHits | ListingSelection:
    """Materialize the ordered prefix, or defer a grouped read-only page."""
    skipped = 0
    if skip is not None:
        head, offset = skip
        stop = min(offset, len(positions))
        if stop > head:
            # Only the fixed grouping head can collapse. Every omitted raw
            # row is before offset even before collapsing, hence cannot be
            # visible. Keep enough tail for the worst possible collapse.
            skipped = stop - head
            positions = [*positions[:head], *positions[stop:]]
    if (os.environ.get("AUTOFIND_LAZY_LISTING_PAGE", "0") == "1"
            and skip is not None and skip[0] == GROUP_WINDOW and skip[1] >= 0
            and len(positions) >= 128 and type(index) is nameindex.NameIndex
            and store.readonly and not store.sealed):
        return ListingSelection(index, positions, matched_total, skipped)
    return _materialize_listing_hits(store, index, positions, matched_total, skipped)


def _materialize_listing_hits(
    store, index, positions, matched_total: int, skipped: int,
    known_image_meta: dict[int, tuple[int, int, int]] | None = None,
) -> _ListingHits:
    sizes = index.sizes
    mtimes = index.mtimes
    ids = index.ids
    hits = []
    for position in positions:
        file_id = int(ids[position])
        hits.append(Hit(
            file_id=file_id,
            path=index.path(position),
            kind=index.kind(position),
            score=0.0,
            snippet="",
            name=index.name(position),
            ord=0,
            mtime=float(mtimes[position]),
            size=int(sizes[position]),
            channels=("filter",),
        ))
    usage = store.usage_for(hit.file_id for hit in hits)
    for hit in hits:
        hit.opens, hit.last_open = usage.get(hit.file_id, (0, 0.0))
    image_hits = [hit for hit in hits if hit.is_image]
    if image_hits:
        known = known_image_meta or {}
        missing = [hit.file_id for hit in image_hits if hit.file_id not in known]
        meta = store.image_meta(missing) if missing else {}
        for hit in image_hits:
            values = known.get(hit.file_id, meta.get(hit.file_id))
            if values is not None:
                hit.width, hit.height, hit.phash = values
    pins = store.pinned_ids({hit.file_id for hit in hits}) if len(hits) <= 4096 else store.pinned_ids()
    for hit in hits:
        hit.pinned = hit.file_id in pins
    return _ListingHits(hits, matched_total, skipped)


def _apply_group(lead: Hit, item: Group) -> None:
    if item.members:
        lead.group_size = item.size
        lead.group_reason = item.reason
        lead.group_members = tuple(member.file_id for member in item.members)


def _materialize_listing_page(
    store: Store, selection: ListingSelection, offset: int, limit: int,
) -> tuple[list[Hit], int, int]:
    window = _grouping_window(offset, limit, selection.matched_total)
    rows, collapsed, meta = select_visible(
        store, selection, window, offset - selection.skipped, limit,
    )
    visible = _materialize_listing_hits(
        store, selection.index, [position for position, _ in rows],
        selection.matched_total, selection.skipped, meta,
    )
    for hit, (_, item) in zip(visible, rows):
        if item is not None:
            _apply_group(hit, item)
    return visible, selection.matched_total - collapsed, collapsed


def phrase_words_in_order(haystack: str, phrase: str) -> bool:
    """Every word of a quoted phrase appears, in the user's order.

    FTS5 phrases enforce adjacency and order inside one chunk; the in-RAM BM25
    channel and name/path matching do not. This check is the last gate before a
    hit is emitted, so all channels obey the same word order.
    """
    words = TOKEN_RE.findall(phrase.lower())
    return not words or _ordered_word_prefixes(haystack.lower(), words)


def _ordered_word_prefixes(lowered: str, words: Sequence[str]) -> bool:
    """Greedy token-prefix match, skipping nonmatches in str.find's C loop."""
    start = 0
    for word in words:
        rejected = 0
        while True:
            position = lowered.find(word, start)
            if position < 0:
                return False
            # TOKEN_RE is a Unicode alphanumeric run (underscore excluded).
            # A substring starting inside such a run cannot be a token prefix.
            token = TOKEN_RE.match(lowered, position)
            if token is None:
                return False  # words were produced by TOKEN_RE, defensively
            start = token.end()
            if position == 0 or not lowered[position - 1].isalnum():
                break
            rejected += 1
            if rejected >= 32:
                # A word can occur frequently inside other words. After a
                # small bounded number of failed probes, the old token scan
                # is cheaper than finding and re-scanning every such suffix.
                for match in TOKEN_RE.finditer(lowered, start):
                    if match.group().startswith(word):
                        start = match.end()
                        break
                else:
                    return False
                break
    return True


def build_match_query(text: str, max_terms: int = 16) -> str | None:
    """Turn free text into a safe FTS5 query: quoted terms, OR-joined, prefix-matched.

    Russian has no stemmer in SQLite, so a query for «схема» misses «схемы» and
    «схеме». For words long enough to be unambiguous the term is also added as a
    shortened prefix, which is a cheap stand-in for stemming. Short words are
    left alone: «база» -> «ба» would match half the corpus.

    CJK runs become phrases of the same bigrams the index stored
    (see core/cjk.py): `数据库` arrives as `"数据 据库"`, which is a phrase in
    the one FTS table and enforces the original character order.
    """
    groups: list[list[str]] = []
    for token in TOKEN_RE.findall(text):
        token = token.lower()
        # Split into alternating CJK / non-CJK pieces, keeping both: a mixed
        # token like `CUDA数据` is a normal term plus a CJK phrase.
        for segment in re.split(f"({CJK_RE.pattern})", token):
            if not segment:
                continue
            if CJK_RE.fullmatch(segment):
                if len(segment) == 1:
                    groups.append([f'"{segment}"'])  # an exact char, a star is noise
                    continue
                phrase = cjk_query_phrase(segment)
                if phrase:
                    groups.append([f'"{phrase}"'])
                continue
            if len(segment) < 2:
                continue
            # One group per word: the full spelling and, for long words, its
            # shortened prefix (cheap stemming) are OR'd together; separate
            # words are AND'd so FTS5 ranks an intersection, not a union.
            group = [f'"{segment}"*']
            if len(segment) >= 6:
                group.append(f'"{segment[:-2]}"*')
            groups.append(group)
    groups = groups[:max_terms]
    if not groups:
        return None
    # AND, not OR: a two-word query that ORs two prefix terms makes FTS5 rank
    # every chunk containing either word (tens of thousands), which measured
    # at ~20 ms versus ~1 ms for the intersection. The caller falls back to the
    # OR form when the strict query finds almost nothing.
    return " AND ".join(
        group[0] if len(group) == 1 else "(" + " OR ".join(group) + ")"
        for group in groups
    )


def build_match_query_or(text: str, max_terms: int = 16) -> str | None:
    """The recall-first fallback: same term groups, OR-joined."""
    strict = build_match_query(text, max_terms)
    if strict is None:
        return None
    return strict.replace(" AND ", " OR ")


def scoped_file_ids(store: Store, prefixes: list[str]) -> set[int]:
    """Every file id under any `in:` prefix, from the in-memory path index.

    Vectorised over the lowered path blob — one byte comparison per prefix
    byte — instead of the per-path Python `startswith` loop it replaced.
    Buys fusion slots that matches() would otherwise waste on out-of-scope
    candidates.
    """
    index = nameindex.load(store)
    wanted = [prefix.lower().rstrip(r"\/") for prefix in prefixes]
    positions = index.scope_positions(wanted)
    return {int(fid) for fid in index.ids[positions].tolist()}


def _verify_tri(
    files: Sequence[int], best_chunk_by_file: dict, query_text: str
) -> list[int]:
    """Trigram candidates verified against the raw chunk text.

    The OR over 3-grams reaches for anything sharing three letters with the
    query; before those candidates earn rank positions their chunk has to show
    real evidence: the term itself, or at least two of that term's grams as
    substrings. The folded tier in kensaku verifies the same way.
    """
    terms = [
        token.lower()
        for token in TOKEN_RE.findall(query_text)
        if len(token) >= 4 and not CJK_RE.search(token)
    ]
    grams = {term: {term[i : i + 3] for i in range(len(term) - 2)} for term in terms}
    if not grams:
        return list(files)
    kept: list[int] = []
    for fid in files:
        row = best_chunk_by_file.get(fid)
        text = row["text"].lower() if row is not None else ""
        for term, gram_set in grams.items():
            if term in text or sum(1 for gram in gram_set if gram in text) >= 2:
                kept.append(fid)
                break
    return kept


# Suggestion results repeat: the same typo comes back while the user edits the
# query, and every miss costs a difflib pass over the chunks the typo tier
# reached. One advisory entry per query term — a reindex may change the
# vocabulary underneath, so the cache stays small and the value is only a
# "did you mean" hint, never a result row.
_SUGGEST_CACHE: dict[str, str | None] = {}
_SUGGEST_CACHE_MAX = 8192


def _suggest_term(query_text: str, best_chunk_by_file: dict) -> str | None:
    """A corrected spelling from the chunks the typo tier reached.

    The candidates are rank-ordered, so the first close spelling of a query
    term wins — the same document the user is probably looking for.
    """
    terms = [
        token.lower()
        for token in TOKEN_RE.findall(query_text)
        if len(token) >= 4 and not CJK_RE.search(token)
    ]
    if not terms:
        return None
    # Single-term queries are the typo case; cache them. A multi-term query
    # mixes corrections from several terms, so its answer is not per-term.
    cached = len(terms) == 1
    if cached and terms[0] in _SUGGEST_CACHE:
        return _SUGGEST_CACHE[terms[0]]
    best: tuple[float, str] | None = None
    term_counts = [(term, Counter(term)) for term in terms]
    examined = 0
    # One difflib per distinct word, in rank order so ties break the way the
    # comment below promises: the reached chunks repeat the same vocabulary
    # (`budget review`, `readme`), and a per-chunk set re-ran SequenceMatcher
    # on words already scored.
    seen: set[str] = set()
    for row in best_chunk_by_file.values():
        for word in TOKEN_RE.findall(row["text"].lower()):
            if word in seen:
                continue
            seen.add(word)
            if len(word) < 4 or CJK_RE.search(word):
                continue
            for term, counts in term_counts:
                if word == term:
                    continue
                total = len(term) + len(word)
                # SequenceMatcher cannot exceed length or multiset overlap.
                # Strictly improving the incumbent preserves first-word ties.
                upper = 2.0 * min(len(term), len(word)) / total
                if upper < 0.78 or (best is not None and upper <= best[0]):
                    continue
                shared = sum(min(count, word.count(char)) for char, count in counts.items())
                upper = 2.0 * shared / total
                if upper < 0.78 or (best is not None and upper <= best[0]):
                    continue
                ratio = difflib.SequenceMatcher(None, term, word).ratio()
                if ratio >= 0.78 and (best is None or ratio > best[0]):
                    best = (ratio, word)
        examined += 1
        if examined >= 30:
            break
    answer = best[1] if best else None
    if cached:
        if len(_SUGGEST_CACHE) >= _SUGGEST_CACHE_MAX:
            _SUGGEST_CACHE.clear()
        _SUGGEST_CACHE[terms[0]] = answer
    return answer


# --------------------------------------------------------------------- fuzzy

def fuzzy_files(
    store: Store, text: str, limit: int, fast: bool | None = None
) -> list[tuple[int, float]]:
    """Compatibility facade for fuzzy file-name candidate retrieval."""
    return name_candidates(store, text, limit, fast)


def _resolve_sort(requested: str | None, parsed: ParsedQuery, listing: bool) -> str:
    for candidate in (requested, parsed.sort):
        if candidate in SORTS:
            return candidate
    return "newest" if listing else "best"


# ------------------------------------------------------------------- listing

def _basename_mask(index, fragment: str) -> np.ndarray:
    """Exact basename substring over the existing packed lowered path blob.

    Scan the suffix to the record delimiter so a directory-only match never
    qualifies. Rare malformed embedded NULs use the canonical path predicate.
    No extra persistent index, decoded path lists, or unbounded match arrays.
    """
    from itertools import islice

    lowered = fragment.lower()
    if not lowered:
        return np.ones(len(index), dtype=bool)
    matched = np.zeros(len(index), dtype=bool)
    if "/" in lowered or "\\" in lowered:
        return matched
    if "\0" in lowered or len(lowered) > 4096:
        return np.fromiter(
            (lowered in index.path(i).lower().rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
             for i in range(len(index))), dtype=bool, count=len(index),
        )
    needle = lowered.encode("utf-8", "surrogatepass")
    pattern = re.compile(re.escape(needle) + rb"[^/\\\x00]*\x00")
    found = pattern.finditer(memoryview(index.path_lower_array))
    offsets = index.path_lower_offsets
    while True:
        ends = np.fromiter((m.end() for m in islice(found, 4096)), dtype=np.int64)
        if not len(ends):
            break
        rows = np.searchsorted(offsets, ends, side="left") - 1
        exact = ends == offsets[rows + 1]
        matched[rows[exact]] = True
        for position in rows[~exact].tolist():
            if lowered in index.path(position).lower().rsplit("\\", 1)[-1].rsplit("/", 1)[-1]:
                matched[position] = True
    return matched


def _filter_basename_fragments(index, matched: np.ndarray, positive: Sequence[str],
                               negative: Sequence[str]) -> None:
    """Apply name predicates without rescanning the whole path blob for tiny scopes."""
    filters = [(fragment, True) for fragment in positive]
    filters.extend((fragment, False) for fragment in negative)
    if not filters:
        return
    threshold = max(64, min(2048, len(index) // 64)) if len(index) >= _NARROW_FALLBACK_MIN_ROWS else 0
    for i, (fragment, include) in enumerate(filters):
        count = int(np.count_nonzero(matched))
        if not count:
            return
        if count <= threshold:
            positions = np.flatnonzero(matched)
            # One canonical lowercase basename per eligible row, applying all
            # remaining conjunctive filters. Do not retain a decoded path view.
            required = [value.lower() for value, keep in filters[i:] if keep]
            rejected = [value.lower() for value, keep in filters[i:] if not keep]
            cached = getattr(index, "_paths_view", None)
            for position in positions.tolist():
                path = cached[position] if cached is not None else index.path(position)
                base = basename(path.lower())
                if (not all(value in base for value in required)
                        or any(value in base for value in rejected)):
                    matched[position] = False
            return
        mask = _basename_mask(index, fragment)
        matched &= mask if include else ~mask
        del mask


def _exclude_path_substrings(index, matched: np.ndarray, positions: np.ndarray,
                            fragments: Sequence[str]) -> None:
    """Apply exact lowercased path exclusions without retaining decoded paths."""
    from itertools import islice

    lowered = tuple(fragment.lower() for fragment in fragments)
    if len(lowered) > 1:
        lowered = tuple(dict.fromkeys(lowered))
    if any(not fragment for fragment in lowered):
        matched[positions] = False
        return
    if (1 < len(lowered) <= 8 and sum(map(len, lowered)) <= 4096
            and not any("\0" in value for value in lowered)):
        # Excluding a shorter literal also excludes any containing literal.
        lowered = tuple(value for value in lowered if not any(
            len(other) < len(value) and other in value for other in lowered
        ))
    narrow = len(positions) < max(64, len(index) // 8)
    # A previous operation may already have materialized the decoded column.
    # Reuse it for small scopes rather than copying packed slices, but never
    # create that potentially large view just for this predicate.
    cached_paths = getattr(index, "_paths_view", None)
    if narrow and cached_paths is not None:
        for position in positions.tolist():
            path = cached_paths[position].lower()
            if any(fragment in path for fragment in lowered):
                matched[position] = False
        return
    if any("\0" in fragment for fragment in lowered):
        # A NUL-containing needle may match an embedded (not record-ending)
        # NUL. The canonical string predicate distinguishes those cases.
        for position in positions.tolist():
            path = index.path(position).lower()
            if any(fragment in path for fragment in lowered):
                matched[position] = False
        return
    blob = memoryview(index.path_lower_array)
    offsets = index.path_lower_offsets
    needles = tuple(dict.fromkeys(fragment.encode("utf-8", "surrogatepass") for fragment in lowered))
    if (narrow or len(needles) > 8
            or sum(map(len, needles)) > 4096):
        # Narrow scopes should not scan the whole corpus. Read only their
        # lowercased records, without decoding or caching the entire column.
        # Packed sidecar int64 offsets can be unaligned (PEP 3118 "=q").
        bounds = memoryview(offsets).cast("B").cast("q")
        for position in positions.tolist():
            path = bytes(blob[bounds[position]:bounds[position + 1]])
            if any(needle in path for needle in needles):
                matched[position] = False
        return
    for i, needle in enumerate(needles):
        needle = re.escape(needle)
        # Separate literal patterns preserve the regex engine's fast prefix
        # scan (an alternation can inspect every byte). Consume the rest of
        # each record after the first match; no needle spans NUL separators.
        pattern = re.compile(needle + rb"[^\x00]*\x00")
        found = pattern.finditer(blob)
        while True:
            starts = np.fromiter((m.start() for m in islice(found, 4096)), dtype=np.int64)
            if not len(starts):
                break
            matched[np.searchsorted(offsets, starts, side="right") - 1] = False
        if i + 1 < len(needles):
            remaining = int(np.count_nonzero(matched))
            if not remaining:
                return
            if remaining < max(64, len(index) // 64):
                rest = lowered[i + 1:]
                for position in np.flatnonzero(matched).tolist():
                    path = (cached_paths[position] if cached_paths is not None else index.path(position)).lower()
                    if any(fragment in path for fragment in rest):
                        matched[position] = False
                return


def _exclude_directory_scopes(index, matched: np.ndarray, prefixes: Sequence[str]) -> None:
    """Exclude exact directory prefixes, preserving separator and case semantics."""
    from itertools import islice

    normalized = tuple(dict.fromkeys(prefix.lower().rstrip("\\/") for prefix in prefixes))
    normalized = tuple(prefix for prefix in normalized if prefix)
    if not normalized:
        return
    if (1 < len(normalized) <= 8 and sum(map(len, normalized)) <= 4096
            and not any("\0" in value for value in normalized)):
        # A parent directory exclusion subsumes every explicitly excluded
        # descendant; retaining it cannot change the admitted result set.
        normalized = tuple(value for value in normalized if not any(
            len(other) < len(value) and value.startswith(other) and value[len(other)] in "\\/"
            for other in normalized
        ))
    if (int(matched.sum()) < max(64, len(index) // 32)
            or len(normalized) > 8 or sum(map(len, normalized)) > 4096
            or any("\0" in prefix for prefix in normalized)):
        # Avoid whole-corpus scans for tiny scopes and bound work for very
        # long or malformed needles using the canonical string predicate.
        cached_paths = getattr(index, "_paths_view", None)
        for row in np.flatnonzero(matched).tolist():
            path = (cached_paths[row] if cached_paths is not None else index.path(row)).lower()
            if any(path == prefix or (path.startswith(prefix) and path[len(prefix)] in "\\/")
                   for prefix in normalized):
                matched[row] = False
        return
    blob = memoryview(index.path_lower_array)
    offsets = index.path_lower_offsets
    for i, prefix in enumerate(normalized):
        encoded = prefix.encode("utf-8", "surrogatepass")
        matches = re.compile(re.escape(encoded) + rb"[^\x00]*\x00").finditer(blob)
        while True:
            starts = np.fromiter((m.start() for m in islice(matches, 4096)), dtype=np.int64)
            if not len(starts):
                break
            rows = np.searchsorted(offsets, starts, side="right") - 1
            rows = rows[starts == offsets[rows]]
            if not len(rows):
                continue
            ends = offsets[rows] + len(encoded)
            next_bytes = index.path_lower_array[ends]
            normal = (ends == offsets[rows + 1] - 1) | (next_bytes == 47) | (next_bytes == 92)
            matched[rows[normal]] = False
            # The canonical path accessor strips trailing NULs. An exact
            # malformed path may have multiple NULs before its delimiter.
            for row in rows[(~normal) & (next_bytes == 0)].tolist():
                if index.path(row).lower() == prefix:
                    matched[row] = False
        if i + 1 < len(normalized):
            remaining = int(np.count_nonzero(matched))
            if not remaining:
                return
            if remaining < max(64, len(index) // 64):
                # Earlier broad exclusions may leave only a small folder.
                # Reuse the canonical narrow predicate for remaining prefixes.
                _exclude_directory_scopes(index, matched, normalized[i + 1:])
                return


def _bounded_glob_masks(masks: Sequence[str]) -> bool:
    return len(masks) <= 32 and all(len(mask) <= 4096 for mask in masks)


def _simple_glob_masks(masks: Sequence[str]) -> bool:
    # Custom type tabs most often use suffix globs (*.pdf, *.tar.gz) and
    # substring globs (*screenshot*). Complex or ambiguous masks keep fnmatch.
    if not _bounded_glob_masks(masks):
        return False
    for mask in masks:
        if not mask.startswith("*") or mask != mask.lower():
            return False
        literal = mask[1:-1] if mask.endswith("*") else mask[1:]
        if not literal or any(ch in literal for ch in "*?[]/\\\x00"):
            return False
    return True


def _basename_glob_mask(index, masks: Sequence[str]) -> np.ndarray:
    """Exact OR of simple globs against the packed lowercased paths."""
    from itertools import islice

    found = np.zeros(len(index), dtype=bool)
    blob = memoryview(index.path_lower_array)
    offsets = index.path_lower_offsets
    for mask in dict.fromkeys(masks):
        if mask.endswith("*"):
            found |= _basename_mask(index, mask[1:-1])
            continue
        suffix = mask[1:]
        # The suffix contains no separator or NUL, so a match ending at
        # the record delimiter must belong to the final basename.
        needle = suffix.encode("utf-8", "surrogatepass")
        matches = re.compile(re.escape(needle) + rb"\x00").finditer(blob)
        while True:
            ends = np.fromiter((m.end() for m in islice(matches, 4096)), dtype=np.int64)
            if not len(ends):
                break
            rows = np.searchsorted(offsets, ends, side="left") - 1
            exact = ends == offsets[rows + 1]
            found[rows[exact]] = True
            for row in rows[~exact].tolist():
                # Malformed embedded/trailing NULs need string accessor parity.
                base = index.path(row).lower().rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
                if base.endswith(suffix):
                    found[row] = True
    return found


def _match_glob_candidates(index, matched: np.ndarray, masks: Sequence[str], *, allow_native: bool = False) -> None:
    """Filter eligible packed rows using exact fnmatchcase semantics."""
    if allow_native:
        from .native_tab_masks import filter_name_tab

        if filter_name_tab(index, matched, masks):
            return

    from fnmatch import translate

    positions = np.flatnonzero(matched)
    # A mixed tab may contain broad literal globs and more expensive patterns.
    # Prove matches with the packed byte predicates first, then evaluate the
    # canonical Unicode glob only for rows not already admitted by the OR.
    if len(positions) >= max(64, len(index) // 32):
        simple = [mask for mask in masks if _simple_glob_masks((mask,))]
        if simple:
            admitted = _basename_glob_mask(index, simple)
            masks = [mask for mask in masks if not _simple_glob_masks((mask,))]
            if not masks:
                matched &= admitted
                return
            positions = np.flatnonzero(matched & ~admitted)
    predicates = tuple(re.compile(translate(mask)).match for mask in dict.fromkeys(masks))
    cached_paths = getattr(index, "_paths_view", None)
    for position in positions.tolist():
        path = cached_paths[position] if cached_paths is not None else index.path(position)
        base = basename(path.lower())
        if not any(predicate(base) for predicate in predicates):
            matched[position] = False


def _exclude_path_regexes(index, matched: np.ndarray, patterns: Sequence[str]) -> None:
    """Canonical case-insensitive path exclusions, compiled once per query."""
    compiled = []
    for pattern in patterns:
        if _regex_is_unsafe(pattern):
            continue
        try:
            compiled.append(re.compile(pattern, re.IGNORECASE))
        except re.error:
            continue
    if not compiled:
        return
    # Keep path text exactly as the row predicate sees it (Unicode regex
    # IGNORECASE is not equivalent to matching lowercased UTF-8 bytes).
    cached_paths = getattr(index, "_paths_view", None)
    for position in np.flatnonzero(matched).tolist():
        path = cached_paths[position] if cached_paths is not None else index.path(position)
        if any(pattern.search(path) for pattern in compiled):
            matched[position] = False


def _simple_index_filters(parsed: ParsedQuery) -> bool:
    """Whether all row predicates are backed by the compact file arrays."""
    if not any((
        parsed.exts, parsed.not_exts, parsed.kinds, parsed.not_kinds, parsed.in_paths,
        parsed.modified, parsed.size, parsed.not_contents, parsed.not_content_phrases, parsed.not_paths,
        parsed.names, parsed.not_names, parsed.not_in_paths, parsed.masks, parsed.not_regexes,
        parsed.tags, parsed.collections, parsed.ocr_terms, parsed.email_from, parsed.email_subject,
    )):
        return False
    return not any((
        any(term.field != "name" for term in parsed.terms), not _bounded_glob_masks(parsed.masks),
        parsed.contents, parsed.regexes,
        parsed.symbols,
    ))


def _listing_numeric_prefix(index, positions: np.ndarray, sort: str, keep: int) -> list[int] | None:
    """Exact oldest/largest prefix without materialising all matching Hits.

    Partition only the numeric column, then break the cutoff tie by the
    canonical path key. No arbitrary tie nominations or full decoded path
    cache are needed. Positions arrive in their original order (stable ties).
    """
    if keep <= 0 or not len(positions):
        return []
    largest = sort == "largest"
    column = index.sizes if largest else index.mtimes
    values = column[positions]
    if not largest and np.isnan(values).any():
        return None  # preserve legacy comparison semantics for malformed metadata

    def key(position: int) -> tuple[int | float, str]:
        primary = -int(column[position]) if largest else float(column[position])
        return (primary, index.path(position))

    if keep >= len(positions):
        return sorted(positions.tolist(), key=key)
    # Use the original int64 values when finding the cutoff; negating the
    # smallest int64 would overflow, and converting size to float loses bits.
    kth = len(positions) - keep if largest else keep - 1
    cutoff = np.partition(values, kth)[kth]
    better = positions[values > cutoff] if largest else positions[values < cutoff]
    tied = positions[values == cutoff]
    # At most keep-1 rows outrank the cutoff. The tie group may be huge (e.g.
    # many identical sizes); heap selection bounds the stored path keys.
    head = sorted(better.tolist(), key=key)
    need = keep - len(head)
    if os.environ.get("AUTOFIND_NATIVE_LISTING", "0") == "1" and type(index) is nameindex.NameIndex:
        from .native_listing import path_prefix_native
        tail = path_prefix_native(index, tied, need, strict_utf8=True)
        if tail is not None:
            return head + tail
    return head + nsmallest(need, map(int, tied), key=index.path)



def _listing_path_prefix(index, positions: np.ndarray, keep: int) -> list[int]:
    """Stable best-sort prefix for filter listings, whose scores are all zero."""
    if keep <= 0 or not len(positions):
        return []
    if os.environ.get("AUTOFIND_NATIVE_LISTING", "0") == "1" and type(index) is nameindex.NameIndex:
        from .native_listing import path_prefix_native
        selected = path_prefix_native(index, positions, keep)
        if selected is not None:
            return selected
    paths = memoryview(index.path_blob_array)
    # Packed sidecars put native int64 offsets after variable-length blobs.
    # NumPy exposes unaligned native arrays as PEP 3118 "=q", which Python
    # memoryview cannot index. Recast through bytes without copying them.
    offsets = memoryview(index.path_offsets).cast("B").cast("q")

    # UTF-8 (including surrogatepass) preserves the original Unicode
    # codepoint order. Strip the same trailing NULs as index.path().
    def key(position: int) -> bytes:
        return bytes(paths[offsets[position]:offsets[position + 1]]).rstrip(b"\x00")

    if keep * 4 >= len(positions):
        return sorted(map(int, positions), key=key)[:keep]
    return nsmallest(keep, map(int, positions), key=key)


def _cold_scoped_order(index, positions: np.ndarray, sort: str, keep: int) -> list[int] | None:
    """A narrow first listing need not construct a global sorted name/time view."""
    if len(index) < 8192 or len(positions) > min(2048, len(index) // 32):
        return None
    if sort == "name" and index._name_order is None:
        # Match the comparator used by the selected NameIndex order mode.
        name_key = index.lower if nameindex.bounded_name_memory_enabled() else lambda i: index.name(i).lower()
        return sorted(positions.tolist(), key=lambda i: (name_key(i), index.path(i)))[:max(0, keep)]
    if sort == "newest" and index._newest_order is None:
        # NaN's non-transitive comparison may affect even valid rows in a
        # whole-index sort. Keep the canonical fallback for malformed times.
        if np.isnan(index.mtimes).any():
            return None
        return sorted(positions.tolist(),
                      key=lambda i: (-index.mtimes[i], index.path(i)))[:max(0, keep)]
    return None


_LISTING_NUMERIC_TILE = 16_384
_LISTING_NUMERIC_MIN_ROWS = 65_536
_LISTING_LAZY_NAMES_MIN_ROWS = 65_536
_LISTING_LAZY_NAMES_CACHE_AFTER = 8192


def _listing_numeric_rows(index, positions: Sequence[int]) -> Iterator[tuple[int, int, float, int]]:
    """Gather exact Python scalar metadata in bounded candidate-order tiles."""
    def blocks():
        for start in range(0, len(positions), _LISTING_NUMERIC_TILE):
            selected = positions[start:start + _LISTING_NUMERIC_TILE]
            block = (slice(selected.start, selected.stop) if isinstance(selected, range)
                     and selected.step == 1 else np.asarray(selected, dtype=np.intp))
            yield zip(selected, index.sizes[block].tolist(), index.mtimes[block].tolist(),
                      index.ids[block].tolist())

    return chain.from_iterable(blocks())


def _listing(
    store: Store,
    parsed: ParsedQuery,
    sort: str,
    since: float | None = None,
    keep: int | None = None,
    skip: tuple[int, int] | None = None,
) -> tuple[list[Hit] | ListingSelection, dict[str, int]]:
    """Filter-only queries: `type:image`, `modified:<7d`, `mode:exhaustive`.

    Runs against the in-memory name index rather than a fresh `SELECT`, so a
    filter-only query does not re-materialise the whole files table.
    """
    index = nameindex.load(store)
    # Resolve path scopes before asking for usage, tags, or decoded name/path
    # views. A path that does not exist can return immediately, which is common
    # when a user types a location from memory.
    scope_positions = None
    if parsed.in_paths:
        for prefix in parsed.in_paths:
            normalized = prefix.lower().rstrip(r"\/")
            if not normalized:
                continue
            positions = index.scope_positions([normalized])
            scope_positions = (
                positions if scope_positions is None
                else np.intersect1d(scope_positions, positions, assume_unique=True)
            )
            if not len(scope_positions):
                return [], {}

    compact_listing = (
        keep is not None and sort in ("name", "newest", "oldest", "largest", "best")
        and _simple_index_filters(parsed)
        and not ((parsed.names or parsed.not_names) and store.sealed)
    )
    # Exact compact metadata filters can shrink a listing before OCR/mail
    # scans. Preserve the canonical sealed and fallback
    # paths, and leave unscoped listings on their existing plan.
    defer_scope = compact_listing and bool(
        (parsed.ocr_terms or parsed.email_from or parsed.email_subject)
        and (scope_positions is not None or parsed.exts or parsed.not_exts
             or parsed.kinds or parsed.not_kinds or parsed.modified is not None
             or parsed.size is not None or since is not None or parsed.masks
             or parsed.names or parsed.not_names or parsed.not_paths or parsed.not_in_paths)
    ) and not store.sealed and (
        # Avoid preparing metadata masks for an absent or tiny OCR corpus;
        # a full membership check is already cheap there. This is a plan
        # choice only, not a kind filter on OCR results.
        (bool(parsed.ocr_terms) and store.image_count() >= 16)
        or (bool(parsed.email_from or parsed.email_subject) and "email" in index.kind_vocab)
    )
    scope = None if defer_scope else _tag_collection_scope(store, parsed)
    if scope is not None and not scope:
        return [], {}

    if compact_listing and keep is not None:
        only_date_bounds = (
            sort == "newest"
            and scope_positions is None and scope is None and not defer_scope
            and not parsed.exts and not parsed.not_exts
            and not parsed.kinds and not parsed.not_kinds
            and parsed.size is None and not parsed.not_contents and not parsed.not_content_phrases
            and not parsed.not_paths and not parsed.not_in_paths
            and not parsed.names and not parsed.not_names and not parsed.masks and not parsed.not_regexes
            and (parsed.modified is not None or since is not None)
        )
        if only_date_bounds:
            low = parsed.modified.low if parsed.modified is not None else None
            high = parsed.modified.high if parsed.modified is not None else None
            if since is not None:
                low = since if low is None else max(low, since)
            times = index.newest_times
            start = 0
            end = len(times)
            if high is not None:
                left, right = 0, end
                while left < right:
                    middle = (left + right) // 2
                    if times[middle] > high:
                        left = middle + 1
                    else:
                        right = middle
                start = left
            if low is not None:
                left, right = start, end
                while left < right:
                    middle = (left + right) // 2
                    if times[middle] >= low:
                        left = middle + 1
                    else:
                        right = middle
                end = left
            positions = np.frombuffer(index.newest_order, dtype=np.uint32)[start:end]
            selected = positions[:max(0, keep)].tolist()
            return _listing_hits_for_positions(
                store, index, selected, len(positions), skip
            ), _index_facets(index, positions)

        matched = np.ones(len(index), dtype=bool)
        if parsed.exts:
            matched[:] = False
            matched[index.extension_positions(tuple(parsed.exts))] = True
        if parsed.not_exts:
            matched[index.extension_positions(tuple(parsed.not_exts))] = False
        if scope_positions is not None:
            scope_mask = np.zeros(len(index), dtype=bool)
            scope_mask[scope_positions] = True
            matched &= scope_mask
        if scope is not None:
            scope_ids = np.fromiter(scope, dtype=np.int64, count=len(scope))
            matched &= np.isin(index.ids, scope_ids)
        if parsed.not_in_paths:
            _exclude_directory_scopes(index, matched, parsed.not_in_paths)
        if parsed.kinds:
            allowed = [
                code for code, kind in enumerate(index.kind_vocab)
                if kind in parsed.kinds
            ]
            matched &= np.isin(index.kind_codes, allowed)
        if parsed.not_kinds:
            rejected = [
                code for code, kind in enumerate(index.kind_vocab)
                if kind in parsed.not_kinds
            ]
            if rejected:
                matched &= ~np.isin(index.kind_codes, rejected)
        if parsed.modified is not None:
            if parsed.modified.low is not None:
                matched &= index.mtimes >= parsed.modified.low
            if parsed.modified.high is not None:
                matched &= index.mtimes <= parsed.modified.high
        if parsed.size is not None:
            if parsed.size.low is not None:
                matched &= index.sizes >= parsed.size.low
            if parsed.size.high is not None:
                matched &= index.sizes <= parsed.size.high
        if since is not None:
            matched &= index.mtimes >= since
        if parsed.masks:
            _match_glob_candidates(index, matched, parsed.masks, allow_native=(
                os.environ.get("AUTOFIND_NATIVE_TAB_MASKS") == "1" and not store.sealed
            ))
        _filter_basename_fragments(index, matched, parsed.names, parsed.not_names)
        matched_positions = np.nonzero(matched)[0]
        if parsed.not_paths and len(matched_positions):
            # Plain negative words also exclude path substrings; evaluate
            # those exact predicates before reading stored document text.
            _exclude_path_substrings(index, matched, matched_positions, parsed.not_paths)
            matched_positions = np.nonzero(matched)[0]
        if parsed.not_regexes and len(matched_positions):
            _exclude_path_regexes(index, matched, parsed.not_regexes)
            matched_positions = np.nonzero(matched)[0]
        if defer_scope:
            if not len(matched_positions):
                return _ListingHits([], 0), {}
            eligible = (set(index.ids[matched_positions].tolist())
                        if len(matched_positions) <= 4096 else None)
            scope = _tag_collection_scope(store, parsed, eligible)
            if scope is not None:
                scope_ids = np.fromiter(scope, dtype=np.int64, count=len(scope))
                if eligible is None:
                    matched &= np.isin(index.ids, scope_ids)
                else:
                    matched[matched_positions] = np.isin(index.ids[matched_positions], scope_ids)
                matched_positions = np.nonzero(matched)[0]
        if (parsed.not_contents or parsed.not_content_phrases or parsed.not_regexes) and len(matched_positions):
            # Stream exact full texts before building Hits. The packed cache
            # supports literal negative contents only, so quoted phrases and
            # regex exclusions always use the canonical full-text predicate.
            text_filter = _text_filter(parsed)
            if text_filter is not None:
                matched_ids = index.ids[matched_positions]
                content_mask = None if (parsed.not_content_phrases or parsed.not_regexes) else store.packed_negative_mask(
                    matched_ids, parsed.not_contents
                )
                if content_mask is None:
                    if parsed.not_regexes:
                        allowed_ids = list(_verify_path_texts(
                            store, matched_ids.tolist(), lambda _fid, text: text_filter(text, ""),
                        ))
                    else:
                        allowed_ids = list(store.iter_matching_file_ids(
                            matched_ids.tolist(), lambda text: text_filter(text, ""),
                        ))
                    content_mask = np.isin(matched_ids, allowed_ids)
                matched[matched_positions] = content_mask
                matched_positions = np.nonzero(matched)[0]
        if not len(matched_positions):
            return _ListingHits([], 0), {}
        facets = _index_facets(index, matched_positions)
        if sort in ("oldest", "largest"):
            selected = _listing_numeric_prefix(index, matched_positions, sort, keep)
        elif sort == "best":
            selected = _listing_path_prefix(index, matched_positions, keep)
        else:
            selected = _cold_scoped_order(index, matched_positions, sort, keep)
            if selected is None:
                order = index.name_order if sort == "name" else index.newest_order
                ordered = np.frombuffer(order, dtype=np.uint32)
                selected = ordered[matched[ordered]][:max(0, keep)].tolist()
        if selected is not None:
            return _listing_hits_for_positions(
                store, index, selected, len(matched_positions), skip
            ), facets

    # `sort:name` with no other filter has a stable precomputed order. A page
    # needs only the bounded grouping window of Hit objects; count and facets
    # come directly from the immutable name index.
    if sort in ("name", "newest") and keep is not None and parsed.is_empty and since is None:
        order = index.name_order if sort == "name" else index.newest_order
        listing_positions: Sequence[int] = order[:max(0, keep)]
        return _listing_hits_for_positions(
            store, index, listing_positions, len(index), skip
        ), _index_facets(index)

    if sort in ("oldest", "largest", "best") and keep is not None and parsed.is_empty and since is None:
        positions = np.arange(len(index))
        selected = (_listing_path_prefix(index, positions, keep) if sort == "best"
                    else _listing_numeric_prefix(index, positions, sort, keep))
        if selected is not None:
            return _listing_hits_for_positions(
                store, index, selected, len(index), skip
            ), _index_facets(index)

    if defer_scope:
        # A numeric-prefix failure falls through to canonical row matching.
        scope = _tag_collection_scope(store, parsed)
    # The canonical fallback is still used by complex filter-only queries and
    # hybrid_search's unsliced listing. A small directory or personal scope
    # must not populate decoded column caches for the entire corpus.
    narrow_positions = None
    narrow_limit = min(2048, len(index) // 32) if len(index) >= 8192 else 0
    if narrow_limit:
        if scope_positions is not None and len(scope_positions) <= narrow_limit:
            narrow_positions = scope_positions
        elif scope is not None and len(scope) <= narrow_limit:
            narrow_positions = np.flatnonzero(np.isin(index.ids, tuple(scope)))
            if scope_positions is not None:
                narrow_positions = np.intersect1d(narrow_positions, scope_positions, assume_unique=True)
    # A narrow personal scope intersected with a broad folder has already
    # passed the exact path admission; keep only its relevant IDs here.
    selected_scope = narrow_positions if narrow_positions is not None else scope_positions
    path_scope = (None if scope_positions is None
                  else set(index.ids[selected_scope].tolist()))
    text_filter = _text_filter(parsed)
    hits: list[Hit] = []
    kinds: list[str] = []
    candidate_positions: Sequence[int]
    numeric_rows: Iterator[tuple[int, int, float, int]]
    paths: Sequence[str] | dict[int, str]
    kinds_all: Sequence[str] | dict[int, str]
    names_all: Sequence[str] | dict[int, str] | None
    if narrow_positions is not None:
        usage = store.usage_for(index.ids[narrow_positions])
        narrow_sizes = {int(i): int(index.sizes[i]) for i in narrow_positions}
        narrow_mtimes = {int(i): float(index.mtimes[i]) for i in narrow_positions}
        narrow_ids = {int(i): int(index.ids[i]) for i in narrow_positions}
        paths = {int(i): index.path(i) for i in narrow_positions}
        kinds_all = {int(i): index.kind(i) for i in narrow_positions}
        names_all = {int(i): index.name(i) for i in narrow_positions}
        if sort in ("name", "newest"):
            local_order = _cold_scoped_order(index, narrow_positions, sort, len(narrow_positions))
            if local_order is None:
                # Already-cached orders (or unusual mtime NaNs) use exactly
                # the global comparator/order, restricted to the small scope.
                wanted = set(map(int, narrow_positions))
                order = index.name_order if sort == "name" else index.newest_order
                local_order = [i for i in order if i in wanted]
            candidate_positions = local_order
        else:
            candidate_positions = narrow_positions.tolist()
        numeric_rows = ((position, narrow_sizes[position], narrow_mtimes[position], narrow_ids[position])
                        for position in candidate_positions)
    else:
        usage = store.usage_map()
        # Broad fallback retains its established fast warm decoded views.
        paths, kinds_all = index.paths, index.kinds
        # A selective canonical filter may inspect a large index while only
        # naming a handful of admitted files. Do not retain every decoded
        # basename in that case. Broad results still warm the established
        # cache after a bounded number of per-hit decodes.
        names_all = (getattr(index, "_names_view", None)
                     if type(index) is nameindex.NameIndex
                     and len(index) >= _LISTING_LAZY_NAMES_MIN_ROWS else index.names)
        if sort == "name":
            candidate_positions = index.name_order
        elif sort == "newest":
            candidate_positions = index.newest_order
        else:
            candidate_positions = range(len(index))
        if len(index) >= _LISTING_NUMERIC_MIN_ROWS:
            numeric_rows = _listing_numeric_rows(index, candidate_positions)
        else:
            sizes, mtimes, ids = index.sizes.tolist(), index.mtimes.tolist(), index.ids.tolist()
            numeric_rows = ((position, sizes[position], mtimes[position], ids[position])
                            for position in candidate_positions)
    for position, size, mtime, file_id in numeric_rows:
        path = paths[position]
        kind = kinds_all[position]
        if path_scope is not None:
            if file_id not in path_scope:
                continue
        if scope is not None and file_id not in scope:
            continue
        if since is not None and mtime < since:
            continue
        if not parsed.matches(
            path, kind, size, mtime, skip_in_paths=path_scope is not None
        ):
            continue
        kinds.append(kind)
        if names_all is None and len(hits) >= _LISTING_LAZY_NAMES_CACHE_AFTER:
            names_all = index.names
        opens, last_open = usage.get(file_id, (0, 0.0))
        hits.append(
            Hit(
                file_id=file_id,
                path=path,
                kind=kind,
                score=0.0,
                snippet="",
                name=index.name(position) if names_all is None else names_all[position],
                ord=0,
                mtime=mtime,
                size=size,
                channels=("filter",),
                opens=int(opens),
                last_open=float(last_open),
            )
        )
    if text_filter is not None:
        hit_paths = {hit.file_id: hit.path for hit in hits}
        if _text_only_verification(parsed):
            text_matches = set(store.iter_matching_file_ids(hit_paths, lambda text: text_filter(text, "")))
        else:
            text_matches = set(_verify_path_texts(
                store, hit_paths, lambda fid, text: text_filter(text, hit_paths[fid]),
            ))
        hits = [hit for hit in hits if hit.file_id in text_matches]
        kinds = [hit.kind for hit in hits]
    image_hits = [hit for hit in hits if hit.is_image]
    if image_hits:
        meta = store.image_meta([hit.file_id for hit in image_hits])
        for hit in image_hits:
            values = meta.get(hit.file_id)
            if values is not None:
                hit.width, hit.height, hit.phash = values
    # A pin has to survive a filter-only listing too, or a starred file would
    # lose its star the moment the user typed `type:pdf`.
    pins = store.pinned_ids({hit.file_id for hit in hits}) if len(hits) <= 4096 else store.pinned_ids()
    if pins:
        for hit in hits:
            hit.pinned = hit.file_id in pins
    if sort not in ("name", "newest"):
        hits.sort(key=_order_key(sort))
    return hits, _facets(kinds)


_LOWER_LITERAL_MIN_CHARS = 1024 * 1024
_LOWER_LITERAL_CHECKS = 1024


def _ascii_case_positions(text: str, char: str) -> Iterator[int]:
    """Merge two C-level literal searches without making a lowered document."""
    upper = char.upper()
    first = text.find(char)
    second = text.find(upper) if upper != char else -1
    while first >= 0 or second >= 0:
        if second < 0 or (first >= 0 and first < second):
            yield first
            first = text.find(char, first + 1)
        else:
            yield second
            second = text.find(upper, second + 1)


def _contains_lower_literal(text: str, needles: Sequence[str]) -> bool:
    """Exact rare-character nomination with bounded short-slice verification."""
    if not needles:
        return False
    if "" in needles:
        return True

    def canonical() -> bool:
        lowered = text.lower()
        return any(needle in lowered for needle in needles)

    if (type(text) is not str or len(text) < _LOWER_LITERAL_MIN_CHARS
            or len(needles) > 8 or max(map(len, needles)) > 256):
        return canonical()
    ascii_source = text.isascii()
    if not ascii_source and (implementation.name != "cpython" or unidata_version != "15.1.0"):
        return canonical()
    active = [needle for needle in needles if not ascii_source or needle.isascii()]
    if not active:
        return False
    prefix = text[:8192]
    if "\u03a3" in prefix:
        return canonical()
    sample = prefix.lower()
    # With no contextual sigma in the prefix, its lowercase is exactly a
    # prefix of the full lowercase, including any code-point expansions.
    if any(needle in sample for needle in active):
        return True
    counts = Counter(sample)
    anchors = [min(dict.fromkeys(needle), key=lambda value: counts[value]) for needle in active]
    # Avoid spending the verification budget on a predictably dense scan.
    # This heuristic affects only cost; canonical fallback remains exact.
    if any(counts[char] * len(text) > _LOWER_LITERAL_CHECKS * len(prefix) for char in anchors):
        return canonical()
    if not ascii_source:
        # Unicode 15.1's 1,432 nonidentity simple lowercase mappings are
        # all nominated by Python's single-character IGNORECASE matcher.
        # Dotted capital I expands; capital sigma lowercasing is contextual.
        # Keep the canonical operation for those cases rather than assume
        # a source span is 1:1 with its full lowercase.
        if "\u0130" in text or "\u03a3" in text:
            return canonical()
    kelvin = not ascii_source and "k" in anchors and "\u212a" in text
    remaining = _LOWER_LITERAL_CHECKS
    for needle, char in zip(active, anchors):
        offset = needle.index(char)
        if char.isascii() and not (char == "k" and kelvin):
            positions = _ascii_case_positions(text, char)
        else:
            # This is an escaped single-character superset, not the user's
            # regex. Verify the complete short slice with exact lower().
            pattern = re.compile(re.escape(char), re.IGNORECASE)
            positions = (match.start() for match in pattern.finditer(text))
        for position in positions:
            remaining -= 1
            if remaining < 0:
                return canonical()  # cap dense/false nominations, no omissions
            start = position - offset
            end = start + len(needle)
            if start >= 0 and end <= len(text) and text[start:end].lower() == needle:
                return True
    return False


def _verify_path_texts(
    store: Store, ids: Iterable[int], predicate: Callable[[int, str], bool],
) -> Iterator[int]:
    """Keep exact per-file verification without retaining two joined texts."""
    for fid, text in store.iter_file_texts(ids):
        accepted = predicate(fid, text)
        del text
        if accepted:
            yield fid


def _text_filter(parsed: ParsedQuery):
    """Compile explicit text constraints, then verify every admitted file.

    Negative constraints must not depend on a global top-k chunk scan: one
    repetitive document could otherwise hide excluded files further down.
    """
    negative = [needle.lower() for needle in parsed.not_contents if needle]
    negative_phrases = [TOKEN_RE.findall(phrase.lower()) for phrase in parsed.not_content_phrases if phrase]
    regexes = []
    for pattern in parsed.not_regexes:
        if pattern and not _regex_is_unsafe(pattern):
            try:
                regexes.append(re.compile(pattern))
            except re.error:
                pass
    contents = [(term.text.lower(), TOKEN_RE.findall(term.text.lower()) if term.phrase else None)
                for term in parsed.terms if term.field == "content" and term.text]
    phrases = [TOKEN_RE.findall(term.text.lower()) for term in parsed.terms
               if term.field == "any" and term.phrase and term.text]
    if not (negative or negative_phrases or regexes or contents or phrases):
        return None
    if negative and not (negative_phrases or regexes or contents or phrases):
        def literal_matches(text: str, path: str) -> bool:
            if type(text) is not str or len(text) < _LOWER_LITERAL_MIN_CHARS:
                lowered = text.lower()
                return not any(needle in lowered for needle in negative)
            return not _contains_lower_literal(text, negative)

        return literal_matches
    if regexes and not (negative or negative_phrases or contents or phrases):
        # Regexes intentionally inspect original case and code points. A
        # complete lowercase copy (possibly four bytes per character) has no
        # bearing on a regex-only verdict.
        def regex_matches(text: str, path: str) -> bool:
            return not any(pattern.search(text) for pattern in regexes)

        return regex_matches

    def matches(text: str, path: str) -> bool:
        lowered = text.lower()
        if any(needle in lowered for needle in negative):
            return False
        if any(_ordered_word_prefixes(lowered, words) for words in negative_phrases):
            return False
        if any(pattern.search(text) for pattern in regexes):
            return False
        for literal, words in contents:
            if words is not None:
                if not _ordered_word_prefixes(lowered, words):
                    return False
            elif literal not in lowered:
                return False
        lowered_path = None
        for words in phrases:
            if _ordered_word_prefixes(lowered, words):
                continue
            if lowered_path is None:
                lowered_path = path.lower()
            if not _ordered_word_prefixes(lowered_path, words):
                return False
        return True

    return matches


def _text_only_verification(parsed: ParsedQuery) -> bool:
    # Any-field quoted phrases may be satisfied by the file path. Regexes
    # keep the canonical per-file predicate path as well.
    return not parsed.not_regexes and not any(
        term.field == "any" and term.phrase and term.text for term in parsed.terms
    )


def _facets(kinds: Sequence[str]) -> dict[str, int]:
    # Counter.count() is C-level; the Python dict loop ran once per row of a
    # 52k listing just to produce four counters.
    return dict(Counter(kinds))


def _index_facets(index, positions=None) -> dict[str, int]:
    codes = index.kind_codes if positions is None else index.kind_codes[positions]
    counts = np.bincount(codes, minlength=len(index.kind_vocab))
    return {
        kind: int(counts[code])
        for code, kind in enumerate(index.kind_vocab)
        if counts[code]
    }


def _tag_collection_scope(store: Store, parsed: ParsedQuery,
                          eligible: set[int] | None = None) -> set[int] | None:
    """The file ids a `tag:` / `collection:` filter admits, or None if unfiltered.

    Tags are AND: `tag:invoice tag:2025` means both. Collections are a union:
    `collection:Work collection:Home` means either, because a collection is a
    place a file lives, and a file can live in two places.
    """
    if not (parsed.tags or parsed.collections or parsed.ocr_terms
            or parsed.email_from or parsed.email_subject):
        return None
    # Each family is combined within itself first: repeated collections are a
    # union (a file can live in several), repeated tags are an intersection.
    # The families are then intersected with each other.
    groups: list[set[int]] = []
    # Ranked search already knows the admitted file IDs. For a bounded pool,
    # use the existing file-ID indexes instead of loading all matching tags
    # or collections. The full listing path and content scopes stay canonical.
    bounded = eligible is not None and len(eligible) <= 4096
    if parsed.tags:
        # The helper already applies AND across tags.
        groups.append(set(store.file_ids_for_tags(parsed.tags, eligible) if bounded
                          else store.file_ids_for_tags(parsed.tags)))
    if parsed.collections:
        # The helper already applies OR across collections, so one call keeps
        # `collection:Work collection:Home` a union instead of an empty set.
        groups.append(set(store.collection_ids_for_names(parsed.collections, eligible) if bounded
                          else store.collection_ids_for_names(parsed.collections)))
    if parsed.ocr_terms:
        groups.append(set(store.ocr_scope(parsed.ocr_terms, eligible) if bounded
                          else store.ocr_scope(parsed.ocr_terms)))
    if parsed.email_from or parsed.email_subject:
        groups.append(set(store.email_scope(parsed.email_from, parsed.email_subject, eligible) if bounded
                          else store.email_scope(parsed.email_from, parsed.email_subject)))
    if not groups:
        return set()
    scope = groups[0]
    for part in groups[1:]:
        scope &= part
    return scope


# -------------------------------------------------------------------- search

def _files_from_chunks(store: Store, results: Sequence[tuple[int, float]], *, include_text: bool = True):
    """Collapse a chunk ranking to file ids, keeping the best chunk per file."""
    ids = [chunk_id for chunk_id, _ in results]
    ordered: list[int] = []
    seen: set[int] = set()
    best_chunk: dict[int, Any] = {}
    # Rank order crosses the SQL batch boundary. Once a file has its best
    # chunk, later batches cannot add evidence for it in this channel.
    # Hydrate only newly represented files; small pools use the indexed
    # row lookup, broad pools keep the existing SQL first-chunk collapse.
    for start in range(0, len(ids), 2000):
        batch = ids[start:start + 2000]
        rows = store.chunk_rows(
            batch, include_text=include_text, first_per_file=True, skip_file_ids=seen
        )
        for chunk_id in batch:
            row = rows.get(chunk_id)
            if row is None:
                continue
            file_id = int(row["file_id"])
            if file_id in seen:
                continue
            seen.add(file_id)
            ordered.append(file_id)
            best_chunk[file_id] = row
    return ordered, best_chunk


# The three retrieval channels (BM25 on SQLite, vectors on the pack, fuzzy
# names on the numpy index) run in parallel: each one releases the GIL for its
# real work (sqlite3_step, BLAS matvec, searchsorted), so a warm query costs
# the slowest channel instead of the sum of all three.
# The pool is created per search_page call (not module-level): a shared pool's
# threads outlive the caller, which segfaults on tests that close the store
# while a stale fuzzy-channel task still holds the connection.


def _rank(
    store: Store,
    embedder,
    query: str | ParsedQuery,
    candidates: int = 50,
    k: int = RRF_K,
    kinds: Sequence[str] | None = None,
    folder: str | None = None,
    since: float | None = None,
    channels: Sequence[str] = ("bm25", "vector", "fuzzy"),
    weights: dict[str, float] | None = None,
    sort: str | None = None,
    parsed: ParsedQuery | None = None,
    usage: dict[int, tuple[int, float]] | None = None,
    doc_dates: bool = False,
    fuzzy_fast: bool | None = None,
    listing_keep: int | None = None,
    listing_skip: tuple[int, int] | None = None,
    deferred_snippets: dict[int, int] | None = None,
    _disable_bounded_plan: bool = False,
    load_usage: bool = False,
    deferred_image_ids: set[int] | None = None,
) -> tuple[list[Hit] | ListingSelection, dict[str, int]]:
    """Rank every matching file. Callers slice; `search_page` needs the total."""
    parsed = parsed or (query if isinstance(query, ParsedQuery) else understand(query))
    if kinds:
        parsed.kinds |= set(kinds)


    if folder:
        parsed.in_paths.append(folder)

    channel_weights = dict(RRF_WEIGHTS)
    channel_weights["vector"] = float(getattr(embedder, "rrf_weight", RRF_WEIGHTS["vector"]))
    if weights:
        channel_weights.update(weights)

    order = _resolve_sort(sort, parsed, listing=False)

    # No free text at all: the query is a pure filter, so list files directly.
    # `sym:` is a filter too, but a listing would answer it with every file in
    # the index, so it is excluded here and served by its own channel below.
    if not parsed.text and not parsed.regexes and not parsed.symbols and not parsed.content_text:
        return _listing(
            store, parsed, _resolve_sort(sort, parsed, listing=True), since,
            keep=listing_keep, skip=listing_skip,
        )

    # mode:exhaustive asks for every matching file, including free text. It
    # used to short-circuit into a filter-only listing and silently drop the
    # query text; give each retrieval channel the whole corpus instead.
    if parsed.mode == "exhaustive":
        pool = max(candidates, int(
            store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        ), int(store.conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]))
    else:
        pool = candidates * 4 if parsed.has_filters else candidates
    bm25_text = " ".join(part for part in (parsed.text, parsed.content_text) if part)
    fuzzy_text = parsed.text or parsed.name_text

    # Definitions, in rank order: exact name, then prefix, then substring. The
    # best symbol per file is kept for the snippet, because "this file defines
    # `parse_query` at line 214" is the answer, not the file name.
    symbol_rows = []
    for needle in parsed.symbols:
        symbol_rows.extend(store.find_symbols(needle, pool))
    symbol_files: list[int] = []
    symbol_best: dict[int, dict] = {}
    for row in symbol_rows:
        file_id = int(row["file_id"])
        if file_id in symbol_best:
            continue
        symbol_best[file_id] = {
            "name": row["name"], "kind": row["kind"],
            "line": int(row["line"]), "text": row["text"],
        }
        symbol_files.append(file_id)

    use_bm25 = "bm25" in channels
    match = build_match_query(bm25_text) if use_bm25 else None

    plan = None
    if not _disable_bounded_plan and search_plan.supports(
        parsed, doc_dates=doc_dates, channels=channels, fuzzy_fast=fuzzy_fast,
        deferred=deferred_snippets is not None,
    ):
        plan = search_plan.build(store, parsed, since=since)
    if plan is not None and not plan.file_ids:
        if plan.fresh(store):
            return [], {}
        plan = None

    # Legacy path-only scopes still use the existing NameIndex strategy.
    # A bounded query instead uses its canonical snapshot metadata, including
    # any path/name/extension filters, rather than a second cached scope.
    early_scope: set[int] | None = set(plan.file_ids) if plan is not None else None
    if plan is None and parsed.in_paths and nameindex.scope_index_enabled():
        for prefix in parsed.in_paths:
            if not prefix.lower().rstrip(r"\/"):
                continue
            ids = scoped_file_ids(store, [prefix])
            early_scope = ids if early_scope is None else early_scope & ids
            if not early_scope:
                return [], {}

    def retry_legacy():
        return _rank(
            store, embedder, parsed, candidates=candidates, k=k, since=since,
            channels=channels, weights=weights, sort=sort, parsed=parsed,
            usage=usage, doc_dates=doc_dates, fuzzy_fast=fuzzy_fast,
            listing_keep=listing_keep, listing_skip=listing_skip, deferred_snippets=deferred_snippets,
            _disable_bounded_plan=True, load_usage=load_usage,
            deferred_image_ids=deferred_image_ids,
        )

    def _lexical_channel():
        if not use_bm25:
            return []
        if early_scope is not None and parsed.mode != "exhaustive":
            return bm25_candidates(store, bm25_text, pool, match, build_match_query_or, scope_ids=early_scope)
        return bm25_candidates(store, bm25_text, pool, match, build_match_query_or)

    def _vector_channel(
        lexical_hits: list[tuple[int, float]],
        tri_hits: Sequence[tuple[int, float]] = (),
    ):
        if "vector" not in channels or not (bm25_text or parsed.text):
            return []
        # A hashed embedder has no notion of meaning — its "semantic" pass is a
        # lexical blur, so when the exact channel already found something it
        # costs a 100k-row matvec and reorders almost nothing: measured top-12
        # overlap against the gated run is 100% on the benchmark corpus and
        # 92-100% on the real index. A real embedder still gets the pass, and
        # so does a query the lexical channel missed. Filters keep it too: the
        # exact channel can be empty *after* the predicate, and then the
        # vectors are the only recall left. Skipping it also keeps numpy out of
        # a cold one-shot CLI process, where importing it costs ~70 ms.
        # `tri_hits` counts as lexical evidence too: the typo tier found a
        # corrected vocabulary term and re-queried it, so a hashed matvec on
        # top of that reorders noise — measured at +25 ms on the bench typo
        # query with zero top-12 overlap gained.
        if (
            (lexical_hits or tri_hits)
            and not parsed.has_filters
            and not getattr(embedder, "semantic", False)
        ):
            return []
        return vector_candidates(store, embedder, bm25_text or parsed.text, pool)

    def _fuzzy_channel():
        if "fuzzy" in channels and fuzzy_text:
            return fuzzy_files(store, fuzzy_text, pool, fast=fuzzy_fast)
        return []

    if plan is not None:
        try:
            retrieved = search_plan.execute(plan, store, embedder, bm25_text, fuzzy_text,
                                            pool, match)
        except (OSError, sqlite3.Error, ValueError, TypeError, UnicodeError, MemoryError, RuntimeError):
            return retry_legacy()
        if not plan.fresh(store):
            return retry_legacy()
        lexical, tri, semantic, fuzzy = (retrieved.lexical, retrieved.typo,
                                         retrieved.vector, retrieved.fuzzy)
        defer_hash = False
    else:
        # Fuzzy is submitted first and lexical runs inline, so the vector gate can
        # see the lexical result before paying for the matvec. The vector pass runs
        # on this thread, which still overlaps the fuzzy scan — the pool only had
        # three slots, and one of them was wasted submitting a gated no-op.
        fuzzy_future = _CHANNEL_POOL.submit(_fuzzy_channel) if "fuzzy" in channels and fuzzy_text else None
        try:
            lexical = _lexical_channel()
            # Typo retrieval is lexical evidence for the vector gate too.
            tri = []
            if use_bm25 and len(lexical) < 3 and bm25_text:
                tri = store.bm25_typo(bm25_text, pool if parsed.mode == "exhaustive" else min(pool, 25))
            defer_hash = use_bm25 and not lexical and not tri and not getattr(embedder, "semantic", False)
            semantic = [] if defer_hash else _vector_channel(lexical, tri)
            fuzzy = fuzzy_future.result() if fuzzy_future is not None else []
        finally:
            # The worker may still be reading SQLite when either inline channel
            # raises. Never let a caller close its Store before that work ends.
            if fuzzy_future is not None and not fuzzy_future.cancel():
                wait((fuzzy_future,))
    regex_rows = []
    for pattern in parsed.regexes:
        # Compile each expression in its own scope: an inline flag at the
        # start of a user expression is invalid inside a wrapper group.
        regex_rows.extend(store.regex_chunks(pattern, pool * 2))

    # No lexical match, no fuzzy match and a non-semantic embedder means every
    # vector "hit" is noise: hashed features have no notion of meaning, so a
    # query like «кофемашина» matches spinner scripts on hash collisions alone.
    if (
        "bm25" in channels
        and not lexical
        and not tri
        and not fuzzy
        and not regex_rows
        and not symbol_files
        and not getattr(embedder, "semantic", False)
    ):
        return [], {}

    if defer_hash:
        semantic = _vector_channel(lexical, tri)

    phrases = [term.text for term in parsed.terms if term.phrase and term.text]
    # Quoted phrases and typo verification need candidate text. For large
    # ordinary result pools, decode only visible snippets and image OCR.
    # Opt-in: extend that deferral to small pools too, where the fixed
    # grouping window can still discard most candidates before display.
    eager = (deferred_snippets is None or bool(phrases) or bool(parsed.content_text)
             or (len(lexical) + len(semantic) < 100
                 and os.environ.get("AUTOFIND_DEFER_SMALL_SNIPPETS", "0") != "1"))
    lexical_files, chunk_rows = _files_from_chunks(store, lexical, include_text=eager)
    tri_files, tri_chunk_rows = _files_from_chunks(store, tri)
    tri_files = _verify_tri(tri_files, tri_chunk_rows, bm25_text)
    chunk_rows.update(tri_chunk_rows)
    if store.vector_is_file_level:
        # One vector per file: the ids are already file ids, so there is no
        # chunk to collapse and no per-chunk snippet to keep.
        semantic_files = [int(file_id) for file_id, _ in semantic]
        semantic_rows: dict = {}
    else:
        semantic_files, semantic_rows = _files_from_chunks(store, semantic, include_text=eager)
    chunk_rows.update(semantic_rows)
    regex_chunk_rows: dict[int, Any] = {}
    for row in regex_rows:
        regex_chunk_rows.setdefault(int(row["file_id"]), row)
    regex_files = list(regex_chunk_rows)
    chunk_rows.update(regex_chunk_rows)

    text_filter = _text_filter(parsed)

    # `in:` pushdown: the scope is resolved against the in-memory path index
    # (one C-level byte scan) and out-of-scope files are dropped before fusion.
    # Without this a narrow folder burns pool slots on files `matches()` would
    # reject anyway, and a `type:`-only query inside a deep scope could miss
    # everything below rank 50.
    scope_ids: set[int] | None = None
    if parsed.in_paths:
        scope_ids = early_scope if early_scope is not None else scoped_file_ids(store, parsed.in_paths)
        if not scope_ids:
            scope_ids = set()
        ranked_scope = {
            "bm25": lexical_files, "tri": tri_files,
            "vector": semantic_files, "fuzzy": fuzzy_files_ids(fuzzy),
            "regex": regex_files, "symbol": symbol_files,
        }
        for name, files in ranked_scope.items():
            ranked_scope[name] = [fid for fid in files if fid in scope_ids]
        lexical_files = ranked_scope["bm25"]
        tri_files = ranked_scope["tri"]
        semantic_files = ranked_scope["vector"]
        # regex and symbol hits go through the same scope: a `re:` hit outside
        # `in:` is exactly the row the user asked to exclude.
        regex_files = ranked_scope["regex"]
        symbol_files = ranked_scope["symbol"]
        if fuzzy:
            # nameindex.search returns (file_id, score) tuples, not dict rows.
            fuzzy = [row for row in fuzzy if int(row[0]) in scope_ids]

    # The same ranked candidates drive metadata lookup and later filtering.
    # Folder scope has already removed out-of-scope channel entries, but
    # allowed() still checks every canonical file path and metadata filter.
    candidate_ids = set(lexical_files) | set(tri_files) | set(semantic_files) | {
        fid for fid, _ in fuzzy
    } | set(regex_files) | set(symbol_files)
    file_rows: dict[int, Any] = {
        fid: row for row in chunk_rows.values()
        if (fid := int(row["file_id"])) in candidate_ids
    }
    missing = candidate_ids.difference(file_rows)
    if plan is not None:
        for plan_row in plan.rows:
            fid = int(plan_row["id"])
            if fid in missing:
                file_rows[fid] = plan_row
                missing.remove(fid)
    # Document-date mode uses the same canonical metadata read for candidates
    # without chunk metadata. Only rows already supplied by other channels
    # need a separate exact date lookup.
    date_needed = doc_dates and parsed.modified is not None and parsed.modified.low is not None
    doc_date_by_id: dict[int, str] = store.doc_dates(file_rows) if date_needed else {}
    missing_ids = list(missing)
    date_fields = {"include_doc_date": True} if date_needed else {}
    for start in range(0, len(missing_ids), 2000):
        for file_row in store.file_rows_by_ids(missing_ids[start:start + 2000], include_name=False,
                                               **date_fields):
            # Keep the canonical SQLite row instead of copying its fields
            # into another per-hit dict. No name-index snapshot substitutes
            # for the current database metadata.
            file_rows[int(file_row["id"])] = file_row

    # `since` also matches the date the document claims for itself, so a
    # receipt screenshotted yesterday still surfaces when dated last March.
    since_iso = None
    if date_needed and parsed.modified is not None and parsed.modified.low is not None:
        since_iso = time.strftime("%Y-%m-%d", time.localtime(parsed.modified.low))

    def allowed(file_id: int) -> bool:
        row = file_rows.get(file_id)
        if row is None:
            return False
        mtime = float(row["mtime"])
        if since is not None and mtime < since:
            return False
        skip_modified = False
        if since_iso:
            if file_id in missing:
                value = row["doc_date"]
                skip_modified = value is not None and str(value) >= since_iso
            else:
                skip_modified = doc_date_by_id.get(file_id, "") >= since_iso
        if (
            parsed.modified is not None
            and not skip_modified
            and not parsed.modified.matches(mtime)
        ):
            return False
        return parsed.matches(
            row["path"], row["kind"], int(row["size"]), mtime, skip_modified=skip_modified
        )

    # Facets over every candidate that survives the filters — not just the
    # sliced page — so `type:` tabs can show real counts, the way kensaku
    # counts its matched set.
    if type(parsed) is ParsedQuery and since is None and not parsed.has_filters:
        # A plain query has no row predicate. Keep the canonical metadata
        # presence check; a stale nomination without a row is still rejected.
        allowed_ids = {fid for fid in candidate_ids if fid in file_rows}
    else:
        allowed_ids = {fid for fid in candidate_ids if allowed(fid)}
    # Tags and collections are a set of file ids the index already knows. The
    # intersection happens here, before the facets, so the tab counts describe
    # the same set the page will show.
    scope = _tag_collection_scope(store, parsed, allowed_ids)
    if scope is not None:
        allowed_ids &= scope
    if text_filter is not None:
        verify_ids = set(allowed_ids)
        if not (parsed.not_contents or parsed.not_content_phrases or parsed.not_regexes):
            # Positive evidence in the best chunk is sufficient; only read
            # the full document for a miss (terms may span several chunks).
            verify_ids = {fid for fid in allowed_ids if not text_filter(
                chunk_rows.get(fid, {}).get("text", ""), file_rows[fid]["path"]
            )}
        allowed_ids -= verify_ids
        if _text_only_verification(parsed):
            allowed_ids.update(store.iter_matching_file_ids(verify_ids, lambda text: text_filter(text, "")))
        else:
            allowed_ids.update(_verify_path_texts(
                store, verify_ids, lambda fid, text: text_filter(text, file_rows[fid]["path"]),
            ))
    if plan is not None and not plan.fresh(store):
        return retry_legacy()
    kind_facets: dict[str, int] = {}
    for fid in allowed_ids:
        kind = file_rows[fid]["kind"]
        kind_facets[kind] = kind_facets.get(kind, 0) + 1

    # Did-you-mean: the typo channel found files for a query the exact channel
    # could not read — one of its chunks probably spells the word right.
    if tri and bm25_text:
        # The typo channel only runs on thin-lexical queries, so a suggestion
        # here is a correction of a degraded query, not noise on a good one.
        suggestion = _suggest_term(bm25_text, tri_chunk_rows)
        if suggestion:
            parsed.hints.append(Hint("did_you_mean", suggestion))

    ranked = {
        "bm25": lexical_files,
        "tri": tri_files,
        "vector": semantic_files,
        "fuzzy": fuzzy_files_ids(fuzzy),
        "regex": regex_files,
        "symbol": symbol_files,
    }
    fused, matched_channels, max_rrf = fuse_ranked_channels(
        ranked, allowed_ids, channel_weights, k
    )

    matched_total = len(fused)
    keep = listing_keep
    bounded_page = (
        keep is not None and keep >= 0 and matched_total > max(4096, keep * 8)
        and listing_skip is not None and listing_skip[1] >= 0
        and keep >= listing_skip[0] + listing_skip[1]
        and deferred_snippets is not None and plan is None
        # Numeric content scopes may add exact supplemental hits after ranking.
        # Unscoped content has already passed the same full-document predicate.
        and (not parsed.content_text or (order != "best" and not (parsed.size or parsed.modified)))
    )
    selected = fused
    if bounded_page and keep is not None and order != "best":
        # Explicit non-relevance order depends only on canonical metadata.
        # Rank the entire set logically, but score/hydrate just the fixed
        # grouping anchors and enough raw rows for the requested page.
        # Keep these keys identical to search_ranking.order_key for Hit.
        def metadata_key(fid: int):
            row = file_rows[fid]
            path = row["path"]
            if order == "name":
                return basename(path).lower(), path
            if order == "largest":
                return -int(row["size"]), path
            mtime = float(row["mtime"])
            return (-mtime if order == "newest" else mtime), path

        selected = {fid: fused[fid] for fid in nsmallest(keep, fused, key=metadata_key)}

    pinned = store.pinned_ids(selected.keys()) if len(selected) <= 4096 else store.pinned_ids()
    now = time.time()
    usage = usage if usage is not None else (store.usage_for(selected) if load_usage else {})
    hits: list[Hit] = []
    snippet_terms = _snippet_terms(bm25_text or parsed.text)
    prepared_name = prepare_name_bonus(fuzzy_text)
    prepared_scores: dict[int, float] = {}
    if bounded_page and keep is not None and order == "best":
        # Relevance uses every candidate including its personal bonuses.
        # Keep the exact rounded score and stable path tie order while
        # avoiding Hit/snippet construction for invisible tail candidates.
        def scored_candidates():
            for fid, contribution in fused.items():
                row = file_rows[fid]
                path = row["path"]
                yield fid, round(finalize_score(
                    contribution / max_rrf, basename(path), path, float(row["mtime"]),
                    now, usage.get(fid, (0, 0.0)), fuzzy_text,
                    pinned=fid in pinned, prepared_name=prepared_name,
                ), 6)

        prepared_scores = dict(nsmallest(
            keep, scored_candidates(), key=lambda item: (-item[1], file_rows[item[0]]["path"]),
        ))
        selected = {fid: fused[fid] for fid in prepared_scores}

    for file_id, score in selected.items():
        row = file_rows[file_id]
        chunk = chunk_rows.get(file_id)
        symbol = symbol_best.get(file_id)
        snippet = ""
        if symbol is not None:
            snippet = symbol_snippet(symbol)
        elif chunk is not None:
            if "text" in chunk:
                snippet = _snippet_from_terms(chunk["text"], snippet_terms)
            elif deferred_snippets is not None:
                deferred_snippets[file_id] = chunk["id"]
        path = row["path"]
        name = basename(path)
        mtime = float(row["mtime"])
        used = usage.get(file_id, (0, 0.0))
        is_pinned = file_id in pinned
        final_score = prepared_scores.get(file_id)
        if final_score is None:
            final_score = round(finalize_score(
                score / max_rrf, name, path, mtime, now, used, fuzzy_text,
                pinned=is_pinned, prepared_name=prepared_name,
            ), 6)
        hits.append(
            Hit(
                file_id=file_id,
                path=path,
                kind=row["kind"],
                score=final_score,
                snippet=snippet,
                name=name,
                ord=int(chunk["ord"]) if chunk is not None else 0,
                mtime=mtime,
                size=int(row["size"]),
                channels=tuple(matched_channels.get(file_id, [])),
                pinned=is_pinned,
                opens=int(used[0]),
                last_open=float(used[1]),
                symbol=f"{symbol['kind']} {symbol['name']}" if symbol is not None else "",
            )
        )

    images = [hit for hit in hits if hit.is_image]
    if deferred_image_ids is not None and len(images) > GROUP_WINDOW:
        # Page ranking never uses dimensions, dHash or snippets as sort keys.
        # Hydrate the grouping window and visible page after sorting instead.
        deferred_image_ids.update(hit.file_id for hit in images)
    elif images:
        if deferred_snippets:
            _fill_snippets(store, images, deferred_snippets, snippet_terms)
        _fill_image_meta(store, images)

    hits.sort(key=_order_key(order))
    if bounded_page:
        return _ListingHits(hits, matched_total), kind_facets
    return (_BoundedRankHits(hits) if plan is not None else hits), kind_facets


def symbol_snippet(symbol: dict | None) -> str:
    """One line: what was defined, where, and the definition itself."""
    if not symbol:
        return ""
    return f"{symbol['kind']} {symbol['name']} · line {symbol['line']} · {symbol['text']}"


def fuzzy_files_ids(results: Sequence[tuple[int, float]]) -> list[int]:
    return [file_id for file_id, _ in results]


def hybrid_search(
    store: Store,
    embedder,
    query: str | ParsedQuery,
    limit: int = 10,
    candidates: int = 50,
    k: int = RRF_K,
    kinds: Sequence[str] | None = None,
    folder: str | None = None,
    since: float | None = None,
    channels: Sequence[str] = ("bm25", "vector", "fuzzy"),
    weights: dict[str, float] | None = None,
    offset: int = 0,
    sort: str | None = None,
    parsed: ParsedQuery | None = None,
    usage: dict[int, tuple[int, float]] | None = None,
    fuzzy_fast: bool | None = None,
) -> list[Hit]:
    """One page of ranked files. `_rank` does the work; this slices the page."""
    hits, _ = _rank(
        store, embedder, query, candidates=candidates, k=k, kinds=kinds, folder=folder,
        since=since, channels=channels, weights=weights, sort=sort, parsed=parsed, usage=usage,
        fuzzy_fast=fuzzy_fast,
    )
    # The deferred selection requires an explicit page grouping window, which
    # the unsliced hybrid rank call above never passes.
    assert not isinstance(hits, ListingSelection)
    return hits[offset:offset + limit]


# No page cache here on purpose: every query re-ranks against the live index
# (the vector pack and name index key themselves on the file stamps), and the
# expensive sub-results — the vector matrix, the name index, the BM25
# postings — are already shared caches at the store layer.
def _fill_image_meta(store: Store, hits: Sequence[Hit]) -> None:
    meta = store.image_meta(hit.file_id for hit in hits)
    for hit in hits:
        if hit.file_id in meta:
            hit.width, hit.height, hit.phash = meta[hit.file_id]


def _fill_pending_images(
    store: Store, hits: Sequence[Hit], pending: set[int],
    snippets: dict[int, int], terms: Sequence[str],
) -> None:
    selected = [hit for hit in hits if hit.file_id in pending]
    if selected:
        _fill_snippets(store, selected, snippets, terms)
        _fill_image_meta(store, selected)
        pending.difference_update(hit.file_id for hit in selected)


def _fill_snippets(store, hits: Sequence[Hit], pending: dict[int, int], terms: Sequence[str]) -> None:
    selected = [(hit, pending.pop(hit.file_id)) for hit in hits if hit.file_id in pending]
    if not selected:
        return
    rows = store.chunk_rows(dict.fromkeys(chunk_id for _, chunk_id in selected))
    for hit, chunk_id in selected:
        if chunk_id in rows:
            hit.snippet = _snippet_from_terms(rows[chunk_id]["text"], terms)


# Bounded exact recovery for explicit content queries. Unlike broad semantic
# nomination, each extra hit must pass the canonical full-document predicate.
# Kept opt-in until workload-specific latency and quality are evaluated.
CONTENT_RECALL_FILES = 4096
CONTENT_RECALL_CHARS = 4 * 1024 * 1024
CONTENT_RECALL_COMPRESSED = 8 * 1024 * 1024


def _supplement_exact_content(
    store: Store, parsed: ParsedQuery, hits: list[Hit], facets: dict[str, int],
    sort: str, usage: dict[int, tuple[int, float]] | None, *, doc_dates: bool,
) -> tuple[list[Hit], dict[str, int]]:
    from . import packed_content, vault

    if os.environ.get("AUTOFIND_CONTENT_RECALL", "0") != "1":
        return hits, facets
    # Size/date are exact numeric SQL predicates and select a bounded subset.
    # No generic free-text relevance changes or semantic candidate injection.
    if (not store.readonly or not parsed.content_text or parsed.text
            or not (parsed.size or parsed.modified) or doc_dates
            or any(t.field != "content" or not t.text.strip()
                   or (t.phrase and not TOKEN_RE.search(t.text)) for t in parsed.terms)
            or any((parsed.regexes, parsed.not_regexes, parsed.not_contents,
                    getattr(parsed, "not_content_phrases", ()), getattr(parsed, "not_phrases", ()),
                    parsed.symbols, parsed.tags,
                    parsed.collections, parsed.ocr_terms, parsed.email_from,
                    parsed.email_subject, parsed.in_paths, parsed.not_in_paths,
                    parsed.names, parsed.not_names, parsed.not_paths, parsed.masks))
            or store.conn.in_transaction):
        return hits, facets
    if not packed_content.LOCK.acquire(blocking=False):
        return hits, facets
    try:
        # Same lock order as existing bounded plaintext operations; no cache is
        # retained, and conforming local vault/seal transitions cannot overlap.
        def stamp():
            if vault.current() is not None or store.sealed or store.get_meta("sealed") not in (None, "0"):
                return None
            if store.conn.in_transaction:
                return None
            return (packed_content.identity(store.path),
                    store.conn.execute("PRAGMA data_version").fetchone()[0],
                    store.conn.execute("PRAGMA schema_version").fetchone()[0],
                    store.get_meta("bm25_content_revision"))

        key = stamp()
        if key is None or key[0] is None or key[0] != store._packed_file_identity:
            return hits, facets
        clauses = []
        params = []
        for column, interval in (("size", parsed.size), ("mtime", parsed.modified)):
            if interval is None:
                continue
            if interval.low is not None:
                clauses.append(f"f.{column} >= ?")
                params.append(interval.low)
            if interval.high is not None:
                clauses.append(f"f.{column} <= ?")
                params.append(interval.high)
        if not clauses:
            return hits, facets
        already = {hit.file_id for hit in hits}
        predicate = _text_filter(parsed)
        if predicate is None:
            return hits, facets
        extras = []
        store.conn.execute("BEGIN")
        try:
            if store.get_meta("sealed") not in (None, "0"):
                return hits, facets
            # Reject overwide numeric scopes using only indexed file metadata.
            # The bounded count needs no order or file_texts JOIN. Keep the
            # original exact byte-budget preflight for eligible scopes.
            count_sql = ("SELECT COUNT(*) FROM (SELECT 1 FROM {} f WHERE "
                         + " AND ".join(clauses) + " LIMIT ?)")
            count_params = (*params, CONTENT_RECALL_FILES + 1)
            try:
                raw_count = store.conn.execute(count_sql.format("file_rows"), count_params).fetchone()[0]
            except sqlite3.OperationalError:
                raw_count = 0  # legacy schema: continue through the canonical path
            # The backing table skips directory joins. Confirm a broad scope
            # against the canonical view before aborting: even orphan rows in
            # an externally edited index must not hide valid candidates.
            if raw_count > CONTENT_RECALL_FILES:
                count = store.conn.execute(count_sql.format("files"), count_params).fetchone()[0]
                if count > CONTENT_RECALL_FILES:
                    return hits, facets
            # Metadata count/length preflight before retrieving compressed bytes.
            rows = store.conn.execute(
                "SELECT f.id, f.path, f.kind, f.size, f.mtime, "
                "COALESCE(t.raw_len,0), COALESCE(length(t.data),0), "
                "COALESCE(length(t.offsets),0) "
                "FROM files f LEFT JOIN file_texts t ON t.hash=f.text_hash WHERE "
                + " AND ".join(clauses) + " ORDER BY f.id LIMIT ?",
                (*params, CONTENT_RECALL_FILES+1),
            )
            missing = {}
            chars = compressed = path_bytes = 0
            for n, (fid, path, kind, size, mtime, length, packed_bytes, offset_bytes) in enumerate(rows, 1):
                if n > CONTENT_RECALL_FILES:
                    return hits, facets
                if fid in already or not parsed.matches(path, kind, int(size), float(mtime)):
                    continue
                if (length > packed_content.MAX_DOC_CHARS or packed_bytes > packed_content.MAX_COMPRESSED
                        or offset_bytes > 1024 or min(length, packed_bytes, offset_bytes) < 0):
                    return hits, facets
                chars += length
                compressed += packed_bytes
                path_bytes += 4 * len(path)
                if (chars > CONTENT_RECALL_CHARS or compressed > CONTENT_RECALL_COMPRESSED
                        or path_bytes > 2 * 1024 * 1024):
                    return hits, facets
                missing[fid] = (path, kind, size, mtime)
            if not missing:
                return hits, facets
            # Decode using the existing bounded current-format decoder. If any
            # row is legacy/malformed, discard the entire supplement, not a
            # misleading partial claim of completeness.
            pins = store.pinned_ids(missing)
            use = usage if usage is not None else store.usage_for(missing)
            terms = _snippet_terms(parsed.content_text)
            ids = list(missing)
            for start in range(0, len(ids), 200):
                batch = ids[start:start+200]
                marks = ",".join("?" * len(batch))
                texts = store.conn.execute(
                    "SELECT f.id,t.hash,t.raw_len,t.block_size,t.offsets,t.data "
                    "FROM files f LEFT JOIN file_texts t ON t.hash=f.text_hash "
                    f"WHERE f.id IN ({marks}) ORDER BY f.id", batch,
                )
                for row in texts:
                    fid = int(row["id"])
                    path, kind, size, mtime = missing[fid]
                    text = packed_content.decode(row)
                    if not predicate(text, path):
                        continue
                    opens, last_open = use.get(fid, (0, 0.0))
                    extras.append(Hit(
                        file_id=fid, path=path, kind=kind, score=0.0,
                        snippet=_snippet_from_terms(text, terms), name=basename(path),
                        ord=0, mtime=float(mtime), size=int(size),
                        channels=("content",), pinned=fid in pins,
                        opens=int(opens), last_open=float(last_open),
                    ))
            images = [hit for hit in extras if hit.is_image]
            if images:
                meta = store.image_meta(hit.file_id for hit in images)
                for hit in images:
                    if hit.file_id in meta:
                        hit.width, hit.height, hit.phash = meta[hit.file_id]
        finally:
            store.conn.rollback()
        if stamp() != key:
            return hits, facets
        if not extras:
            return hits, facets
        # Preserve every existing score and best-ranked prefix. Exact fallback
        # hits expand totals/facets and obey explicit non-relevance ordering.
        combined = list(hits) + extras
        if sort != "best":
            combined.sort(key=_order_key(sort))
        counts = dict(facets)
        for hit in extras:
            counts[hit.kind] = counts.get(hit.kind, 0) + 1
        return combined, counts
    except (OSError, sqlite3.Error, ValueError, TypeError, UnicodeError, MemoryError, zlib.error, struct.error):
        return hits, facets
    finally:
        packed_content.LOCK.release()


def search_page(
    store: Store,
    embedder,
    query: str,
    limit: int = 12,
    offset: int = 0,
    sort: str | None = None,
    parsed: ParsedQuery | None = None,
    usage: dict[int, tuple[int, float]] | None = None,
    group: bool = True,
    applied: list | None = None,
    doc_dates: bool = False,
    fuzzy_fast: bool | None = None,
    load_usage: bool = False,
) -> SearchPage:
    """One query, with the counts and chips the UI needs to explain itself.

    `applied` is the list of dictionary entries the caller already expanded, for
    the clients that build their own `ParsedQuery` (the UI merges filter chips
    into it, the CLI pre-parses). Without it a caller that pre-parses would
    silently lose the expansion, and an alias that works in one client and not
    another is worse than no aliases at all.
    """
    if parsed is None:
        # The dictionary is expanded here rather than in the API because the CLI
        # and the MCP server search through this function too.
        query, applied = expand_aliases(store, query)
    applied = applied or []
    parsed = parsed or understand(query)
    listing = parsed.mode == "exhaustive" or (
        not parsed.text and not parsed.regexes
        and not parsed.content_text and not parsed.symbols
    )
    resolved = _resolve_sort(sort, parsed, listing=listing)
    deferred_snippets: dict[int, int] = {}
    deferred_image_ids: set[int] = set()
    hits, facets = _rank(
        store, embedder, parsed, sort=resolved, parsed=parsed, usage=usage,
        doc_dates=doc_dates, fuzzy_fast=fuzzy_fast, load_usage=load_usage,
        deferred_snippets=deferred_snippets,
        deferred_image_ids=deferred_image_ids,
        listing_keep=(
            # A fixed grouped prefix can collapse completely to one hit;
            # keep enough raw tail for every requested grouped page.
            GROUP_WINDOW + offset + limit if group else offset + limit
        ) if listing and resolved in ("name", "newest", "oldest", "largest", "best") else None,
        listing_skip=(GROUP_WINDOW if group else 0, offset),
    )
    if isinstance(hits, ListingSelection):
        # Only compact filter-only grouped pages can reach this path. Exact
        # content/ranked pages still use their established full Hit lists.
        visible, total, collapsed = _materialize_listing_page(store, hits, offset, limit)
    else:
        bounded_universe = isinstance(hits, _BoundedRankHits)
        hits, facets = _supplement_exact_content(store, parsed, hits, facets, resolved, usage, doc_dates=doc_dates)
        total = getattr(hits, "matched_total", len(hits))
        # The skipped raw rows are never grouping anchors and never visible.
        # Metadata and next_offset still use the original public offset/total.
        page_offset = offset - getattr(hits, "skipped", 0)

        collapsed = 0
        if group and hits:
            window = len(hits) if bounded_universe else _grouping_window(offset, limit, total)
            prefix, tail = hits[:window], hits[window:]
            if deferred_image_ids:
                text = " ".join(part for part in (parsed.text, parsed.content_text) if part)
                _fill_pending_images(store, prefix, deferred_image_ids, deferred_snippets, _snippet_terms(text))
            grouped = group_with_hashes(store, prefix)
            collapsed = len(prefix) - len(grouped)
            hits = []
            for item in grouped:
                lead = cast(Hit, item.representative)
                _apply_group(lead, item)
                hits.append(lead)
            hits.extend(tail)
            total -= collapsed

        visible = hits[page_offset:page_offset + limit]
    if deferred_image_ids:
        text = " ".join(part for part in (parsed.text, parsed.content_text) if part)
        _fill_pending_images(store, visible, deferred_image_ids, deferred_snippets, _snippet_terms(text))
    if deferred_snippets:
        text = " ".join(part for part in (parsed.text, parsed.content_text) if part)
        _fill_snippets(store, visible, deferred_snippets, _snippet_terms(text))
    return SearchPage(
        hits=visible,
        total=total,
        facets=facets,
        chips=[item.as_dict() for item in applied] + [chip.as_dict() for chip in parsed.chips],
        hints=[hint.as_dict() for hint in parsed.hints],
        query=query,
        mode=parsed.mode,
        sort=resolved,
        offset=offset,
        limit=limit,
        approx=not listing,
        groups=total,
        collapsed=collapsed,
    )


def similar_images(store: Store, visual, file_id: int, limit: int = 12) -> list[ImageHit]:
    """Find images that genuinely resemble the given one.

    The cosine ranking only nominates candidates; `SIMILAR_MAX_HAMMING` /
    `SIMILAR_MIN_COSINE` decide which of them are actually similar. There is no
    padding: when nothing clears the bar the result is empty, so the UI can say
    "no similar images" instead of showing twelve unrelated screenshots.
    """
    source = store.image_by_file_id(file_id)
    if source is None:
        return []
    # An image can be indexed before its visual vector is available. The
    # matrix query proves source eligibility in the same SQLite snapshot,
    # rather than decoding every unrelated vector before rejecting it.
    source_id = int(source["id"])
    ids, matrix = store.image_index(dim=None, required_image_id=source_id)
    if not len(ids):
        return []
    positions = np.flatnonzero(ids == source_id)
    if not len(positions):
        return []
    position = int(positions[0])

    scores = matrix @ matrix[position]
    similar = scores >= SIMILAR_MIN_COSINE

    source_phash = int(source["phash"] or 0)
    if source_phash:
        similar |= np.isin(ids, _similar_phash_ids(store, source_phash))
    similar[position] = False

    candidates = np.nonzero(similar)[0]
    if not len(candidates):
        return []
    candidates = candidates[np.argsort(-scores[candidates])][:limit]

    hits: list[ImageHit] = []
    for index in candidates.tolist():
        row = store.conn.execute(
            "SELECT i.id, i.file_id, i.path, i.width, i.height, i.ocr_text FROM images i WHERE i.id = ?",
            (int(ids[index]),),
        ).fetchone()
        if row is None or row["file_id"] is None:
            continue
        hits.append(
            ImageHit(
                image_id=int(row["id"]),
                file_id=int(row["file_id"]),
                path=row["path"],
                score=round(float(scores[index]), 4),
                width=int(row["width"] or 0),
                height=int(row["height"] or 0),
                ocr_text=store._unseal_text(row["ocr_text"] or "")[:MAX_TEXT_FIELD_CHARS],
            )
        )
    return hits


def _similar_phash_ids(store: Store, source: int) -> list[int]:
    """Exact Hamming nominations without constructing a dictionary of every image."""
    sql = "SELECT id, phash FROM images WHERE phash IS NOT NULL"
    params: list[int] = []
    if 0 < source < (1 << 63) and SIMILAR_MAX_HAMMING < 9:
        # Nine disjoint seven-bit blocks cover the 63-bit stored dHash. If
        # at most eight bits differ, at least one block must match exactly.
        # SQL only rejects impossible positive integers; legacy negative,
        # real/text/blob values retain the original Python int/XOR behavior.
        clauses = []
        for shift in range(0, 63, 7):
            mask = 127 << shift
            clauses.append("(phash & ?) = ?")
            params.extend((mask, source & mask))
        sql += " AND (typeof(phash) <> 'integer' OR phash < 0 OR (" + " OR ".join(clauses) + "))"
    # Negative or malformed dHashes use the canonical arbitrary-precision
    # hamming predicate (Python counts bits in abs(xor)).
    return [int(row[0]) for row in store.conn.execute(sql, params)
            if (other := int(row[1] or 0)) and hamming(other, source) <= SIMILAR_MAX_HAMMING]


def visual_text_search(store: Store, visual, query: str, limit: int = 12) -> list[ImageHit]:
    """Text-to-image search. Only CLIP has a text encoder; layout features do not."""
    hits: list[ImageHit] = []
    for image_id, score in visual_image_candidates(store, visual, query, limit):
        row = store.conn.execute(
            "SELECT i.id, i.file_id, i.path, i.width, i.height, i.ocr_text FROM images i WHERE i.id = ?",
            (image_id,),
        ).fetchone()
        if row is None or row["file_id"] is None:
            continue
        hits.append(
            ImageHit(
                image_id=int(row["id"]),
                file_id=int(row["file_id"]),
                path=row["path"],
                score=round(score, 4),
                width=int(row["width"] or 0),
                height=int(row["height"] or 0),
                ocr_text=store._unseal_text(row["ocr_text"] or "")[:MAX_TEXT_FIELD_CHARS],
            )
        )
    return hits


def make_snippet(text: str, query: str, window: int = SNIPPET_WINDOW) -> str:
    return _snippet_from_terms(text, _snippet_terms(query), window=window)


def _snippet_terms(query: str) -> list[str]:
    return [term for term in TOKEN_RE.findall(query.lower()) if len(term) >= 3]


def _snippet_from_terms(
    text: str, terms: Sequence[str], window: int = SNIPPET_WINDOW
) -> str:
    if not terms:
        return text[:window].strip()
    lowered = text.lower()
    positions = []
    for term in terms:
        position = lowered.find(term)
        if position >= 0:
            positions.append(position)
    if not positions:
        return text[:window].strip()
    position = min(positions)
    start = max(position - window // 3, 0)
    end = min(start + window, len(text))
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{text[start:end].strip()}{suffix}"


def rank_paths(hits: Sequence[Hit]) -> list[tuple[str, float]]:
    """Collapse hits into a per-file ranking, keeping the best score."""
    best: dict[str, float] = {}
    for hit in hits:
        best[hit.path] = max(best.get(hit.path, 0.0), hit.score)
    return sorted(best.items(), key=lambda item: -item[1])
