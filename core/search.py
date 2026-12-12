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
import math
import re
import sys
import time
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import cjk, nameindex
from .cjk import cjk_query_phrase
from .config import MAX_TEXT_FIELD_CHARS
from .group import group_hits, hamming
from .lazynp import np

# Re-exported here: tests and older callers import it from core.search.
from .nameindex import subsequence_score  # noqa: F401
from .personal import expand_aliases
from .query import Hint, ParsedQuery, understand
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
# lookups). Group a bounded prefix instead; any row that could affect the
# requested page is inside it, and the rest pass through ungrouped.
GROUP_WINDOW = 512


def _grouping_window(offset: int, limit: int, count: int) -> int:
    return min(count, max(offset + limit, GROUP_WINDOW))
# The tokenization must agree with the index: FTS5's unicode61 splits on
# everything that is not alphanumeric, so an underscore (`readme_00001234`)
# is two tokens inside the index. `\w` keeps the underscore and turned the
# whole name into one quoted phrase that matched nothing — and because the
# strict and the OR forms then came out identical, the fallback never
# widened either. This is byte-for-byte the pattern from core/bm25.py.
TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
CJK_RE = cjk.CJK_RE
SNIPPET_WINDOW = 180

# Bonus weights, lifted from kensaku's `finalize_score`. They are additive on a
# normalised base, so the sum has to stay well under 1.0 or a strong bonus on a
# weak match would beat an exact hit.
NAME_SUBSTRING_BONUS = 0.20
NAME_PREFIX_BONUS = 0.15
# Multi-word free text: a file whose name contains every word is the answer a
# launcher user expects, even when the words are separated by `_`, `-` or `.`.
# The path variant is weaker because a folder match describes location, not the file.
NAME_TOKENS_BONUS = 0.24
NAME_TOKENS_PATH_BONUS = 0.18
RECENCY_WEIGHT = 0.10
RECENCY_TAU_DAYS = 7.0
FRECENCY_WEIGHT = 0.08
FRECENCY_TAU_DAYS = 14.0
# A pinned file is a decision the user made once and should not have to make
# again. Bigger than recency, smaller than a name match: a pin says "I care about
# this", not "this is what I typed".
PIN_BONUS = 0.12
DEPTH_PENALTY = 0.10
DEPTH_SATURATION = 20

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
    """Filter-only hits that may hold a page-sized prefix plus exact total."""

    def __init__(self, hits=(), matched_total: int | None = None):
        super().__init__(hits)
        self.matched_total = len(self) if matched_total is None else matched_total


def _listing_hits_for_positions(store, index, positions, matched_total: int) -> _ListingHits:
    """Materialize the requested prefix of a preordered filter result."""
    sizes = index.sizes
    mtimes = index.mtimes
    ids = index.ids
    paths, names, kinds = index.paths, index.names, index.kinds
    usage = store.usage_map()
    hits = []
    for position in positions:
        file_id = int(ids[position])
        opens, last_open = usage.get(file_id, (0, 0.0))
        hits.append(Hit(
            file_id=file_id,
            path=paths[position],
            kind=kinds[position],
            score=0.0,
            snippet="",
            name=names[position],
            ord=0,
            mtime=float(mtimes[position]),
            size=int(sizes[position]),
            channels=("filter",),
            opens=int(opens),
            last_open=float(last_open),
        ))
    image_hits = [hit for hit in hits if hit.is_image]
    if image_hits:
        meta = store.image_meta([hit.file_id for hit in image_hits])
        for hit in image_hits:
            values = meta.get(hit.file_id)
            if values is not None:
                hit.width, hit.height, hit.phash = values
    pins = store.pinned_ids()
    for hit in hits:
        hit.pinned = hit.file_id in pins
    return _ListingHits(hits, matched_total)


def phrase_words_in_order(haystack: str, phrase: str) -> bool:
    """Every word of a quoted phrase appears, in the user's order.

    FTS5 phrases enforce adjacency and order inside one chunk; the in-RAM BM25
    channel and name/path matching do not. This check is the last gate before a
    hit is emitted, so all channels obey the same word order.
    """
    words = [w for w in re.findall(r"[^\W_]+", phrase.lower(), re.UNICODE) if len(w) > 1]
    if not words:
        return True
    text = haystack.lower()
    position = 0
    for word in words:
        found = text.find(word, position)
        if found < 0:
            return False
        position = found + len(word)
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
            for term in terms:
                if word == term:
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
    """Rank files by name similarity, newest first inside equal scores.

    Delegates to the process-wide in-memory name index: the bloom prefilter is
    one vectorised AND over the whole corpus, so this no longer issues a query
    per keystroke and no longer scales with the number of rows in SQLite.

    A one-shot CLI process has no warm index to amortise, and importing numpy
    for it is most of a cold start. Until numpy is loaded the SQL-backed scan
    answers instead; the app server (numpy already in memory) keeps the fast
    vectorised path. `fast` makes that choice explicit: callers that know their
    environment pass True/False, so an identical query cannot change ranking
    just because some unrelated import happened to load numpy first.
    """
    use_numpy = ("numpy" in sys.modules) if fast is None else fast
    if use_numpy and not nameindex.sidecar_exists(store) and \
            nameindex.file_count(store) > nameindex.LARGE_CORPUS:
        # A 1M-file index needs ~15 s and ~1.5 GB to vectorise; the first query
        # would look hung. The SQL scan answers in ~170 ms instead, and the
        # sidecar (once a build has happened somewhere) is still preferred.
        use_numpy = False
    if not use_numpy:
        return nameindex.search_rows(store, text, limit)
    index = nameindex.load(store)
    return index.search(text, limit)


# ------------------------------------------------------------------- ranking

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
    """RRF base in [0, 1] plus the bonuses that make a launcher feel right."""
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


def _order_key(sort: str):
    if sort == "newest":
        return lambda hit: (-hit.mtime, hit.path)
    if sort == "oldest":
        return lambda hit: (hit.mtime, hit.path)
    if sort == "largest":
        return lambda hit: (-hit.size, hit.path)
    if sort == "name":
        return lambda hit: (hit.name.lower(), hit.path)
    return lambda hit: (-hit.score, hit.path)


def _resolve_sort(requested: str | None, parsed: ParsedQuery, listing: bool) -> str:
    for candidate in (requested, parsed.sort):
        if candidate in SORTS:
            return candidate
    return "newest" if listing else "best"


# ------------------------------------------------------------------- listing

def _simple_index_filters(parsed: ParsedQuery) -> bool:
    """Whether all row predicates are backed by the compact file arrays."""
    if not any((
        parsed.exts, parsed.not_exts, parsed.kinds, parsed.not_kinds, parsed.in_paths,
        parsed.modified, parsed.size,
    )):
        return False
    return not any((
        parsed.terms, parsed.masks,
        parsed.not_paths, parsed.names, parsed.contents, parsed.regexes,
        parsed.not_in_paths, parsed.not_names,
        parsed.not_contents, parsed.not_regexes, parsed.symbols,
        parsed.tags, parsed.collections, parsed.ocr_terms, parsed.email_from,
        parsed.email_subject,
    ))

def _listing(
    store: Store,
    parsed: ParsedQuery,
    sort: str,
    since: float | None = None,
    keep: int | None = None,
) -> tuple[list[Hit], dict[str, int]]:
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

    if (
        keep is not None and sort in ("name", "newest")
        and _simple_index_filters(parsed)
    ):
        only_date_bounds = (
            sort == "newest"
            and scope_positions is None
            and not parsed.exts and not parsed.not_exts
            and not parsed.kinds and not parsed.not_kinds
            and parsed.size is None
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
                store, index, selected, len(positions)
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
        matched_positions = np.nonzero(matched)[0]
        if not len(matched_positions):
            return _ListingHits([], 0), {}
        facets = _index_facets(index, matched_positions)
        selected = []
        if keep > 0:
            order = index.name_order if sort == "name" else index.newest_order
            ordered = np.frombuffer(order, dtype=np.uint32)
            selected = ordered[matched[ordered]][:keep].tolist()
        return _listing_hits_for_positions(
            store, index, selected, len(matched_positions)
        ), facets

    # `sort:name` with no other filter has a stable precomputed order. A page
    # needs only the bounded grouping window of Hit objects; count and facets
    # come directly from the immutable name index.
    if sort in ("name", "newest") and keep is not None and parsed.is_empty and since is None:
        order = index.name_order if sort == "name" else index.newest_order
        positions = order[:max(0, keep)]
        return _listing_hits_for_positions(
            store, index, positions, len(index)
        ), _index_facets(index)

    path_scope = None if scope_positions is None else set(index.ids[scope_positions].tolist())
    usage = store.usage_map()
    scope = _tag_collection_scope(store, parsed)
    if scope is not None and not scope:
        return [], {}
    excluded = _negative_text_ids(store, parsed, max(10_000, len(index) * 8))
    hits: list[Hit] = []
    kinds: list[str] = []
    # One C-level conversion instead of three numpy scalar boxes per row; on
    # a 52k listing that was ~40 ms of pure Python indexing.
    sizes = index.sizes.tolist()
    mtimes = index.mtimes.tolist()
    ids = index.ids.tolist()
    # The name index already keeps lazy decoded views. Use them here instead
    # of slicing/decoding three blobs per row: a 52k listing made 375k tiny
    # bytes copies and 263k numpy scalar lookups to show 12 rows.
    paths = index.paths
    kinds_all = index.kinds
    names_all = index.names
    if sort == "name":
        positions = index.name_order
    elif sort == "newest":
        positions = index.newest_order
    else:
        positions = range(len(index))
    for position in positions:
        path = paths[position]
        kind = kinds_all[position]
        size = sizes[position]
        mtime = mtimes[position]
        file_id = ids[position]
        if path_scope is not None:
            if file_id not in path_scope:
                continue
        if scope is not None and file_id not in scope:
            continue
        if file_id in excluded:
            continue
        if since is not None and mtime < since:
            continue
        if not parsed.matches(
            path, kind, size, mtime, skip_in_paths=path_scope is not None
        ):
            continue
        kinds.append(kind)
        opens, last_open = usage.get(file_id, (0, 0.0))
        hits.append(
            Hit(
                file_id=file_id,
                path=path,
                kind=kind,
                score=0.0,
                snippet="",
                name=names_all[position],
                ord=0,
                mtime=mtime,
                size=size,
                channels=("filter",),
                opens=int(opens),
                last_open=float(last_open),
            )
        )
    image_hits = [hit for hit in hits if hit.is_image]
    if image_hits:
        meta = store.image_meta([hit.file_id for hit in image_hits])
        for hit in image_hits:
            values = meta.get(hit.file_id)
            if values is not None:
                hit.width, hit.height, hit.phash = values
    # A pin has to survive a filter-only listing too, or a starred file would
    # lose its star the moment the user typed `type:pdf`.
    pins = store.pinned_ids()
    if pins:
        for hit in hits:
            hit.pinned = hit.file_id in pins
    if sort not in ("name", "newest"):
        hits.sort(key=_order_key(sort))
    return hits, _facets(kinds)


def _negative_text_ids(store: Store, parsed: ParsedQuery, limit: int) -> set[int]:
    """Files rejected by negated `re:` / `content:` filters, via chunk text."""
    patterns = [
        f"(?:{pattern})" for pattern in parsed.not_regexes
        if pattern and not _regex_is_unsafe(pattern)
    ]
    patterns += [f"(?:{re.escape(needle)})" for needle in parsed.not_contents if needle]
    if not patterns:
        return set()
    rows = store.regex_chunks("|".join(patterns), limit)
    files, _ = _files_from_chunks(store, [(int(row["id"]), 0.0) for row in rows])
    return set(files)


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


def _tag_collection_scope(store: Store, parsed: ParsedQuery) -> set[int] | None:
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
    if parsed.tags:
        # The helper already applies AND across tags.
        groups.append(set(store.file_ids_for_tags(parsed.tags)))
    if parsed.collections:
        # The helper already applies OR across collections, so one call keeps
        # `collection:Work collection:Home` a union instead of an empty set.
        groups.append(set(store.collection_ids_for_names(parsed.collections)))
    if parsed.ocr_terms:
        groups.append(set(store.ocr_scope(parsed.ocr_terms)))
    if parsed.email_from or parsed.email_subject:
        groups.append(set(store.email_scope(parsed.email_from, parsed.email_subject)))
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
    rows = store.chunk_rows(ids) if include_text else store.chunk_rows(ids, include_text=False)
    ordered: list[int] = []
    seen: set[int] = set()
    best_chunk: dict[int, object] = {}
    for chunk_id, _ in results:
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
    deferred_snippets: dict[int, int] | None = None,
) -> tuple[list[Hit], dict[str, int]]:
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
            keep=listing_keep,
        )

    # mode:exhaustive asks for every matching file, including free text. It
    # used to short-circuit into a filter-only listing and silently drop the
    # query text; give each retrieval channel the whole corpus instead.
    if parsed.mode == "exhaustive":
        pool = max(candidates, int(
            store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        ))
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

    pinned = store.pinned_ids()
    use_bm25 = "bm25" in channels
    match = build_match_query(bm25_text) if use_bm25 else None

    def _stable_lexical_ties(hits, *, higher_is_better: bool):
        if len(hits) < 2:
            return hits
        if len({float(score) for _chunk_id, score in hits}) == len(hits):
            return hits[:pool]
        path_order = store.chunk_path_order(chunk_id for chunk_id, _score in hits)
        direction = -1.0 if higher_is_better else 1.0
        return sorted(
            hits,
            key=lambda item: (
                direction * item[1],
                *path_order.get(item[0], ("", 0)),
            ),
        )[:pool]

    def _lexical_channel():
        if not bm25_text:
            return []
        # The in-RAM BM25 (numpy postings) answers in single-digit ms where
        # FTS5 needs ~100; it is built in the background, so the first
        # requests of a fresh server still ride the FTS5 path below. It applies
        # the same CJK bigram transform as the index, so CJK queries work here
        # too — there is one tier, not a main table plus a CJK copy.
        index = store.inram_bm25()
        if index is not None:
            ram_hits = index.search(
                bm25_text,
                pool,
                include_ties=True,
                max_ties=max(pool * 8, 512),
            )
            if ram_hits is None:
                # Large equal-score groups are unusual; let SQLite choose the
                # stable bounded top-N without copying the entire group into
                # Python and building a path map for it.
                return store.bm25(match, pool) if match else []
            return _stable_lexical_ties(
                ram_hits, higher_is_better=True
            )
        if not match:
            return []
        hits = store.bm25(match, pool)
        if len(hits) < 3:
            # Strict AND is fast but requires every word; when it finds almost
            # nothing, re-run the OR form so partial matches still surface.
            wide = build_match_query_or(bm25_text)
            if wide and wide != match:
                broader = store.bm25(wide, pool)
                if len(broader) > len(hits):
                    hits = broader
        return _stable_lexical_ties(hits, higher_is_better=False)

    def _vector_channel(lexical_hits: list[tuple[int, float]], tri_hits: list = ()):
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
        return store.knn(embedder.encode_query(bm25_text or parsed.text), pool)

    def _fuzzy_channel():
        if "fuzzy" in channels and fuzzy_text:
            return fuzzy_files(store, fuzzy_text, pool, fast=fuzzy_fast)
        return []

    # Fuzzy is submitted first and lexical runs inline, so the vector gate can
    # see the lexical result before paying for the matvec. The vector pass runs
    # on this thread, which still overlaps the fuzzy scan — the pool only had
    # three slots, and one of them was wasted submitting a gated no-op.
    fuzzy_future = _CHANNEL_POOL.submit(_fuzzy_channel) if "fuzzy" in channels and fuzzy_text else None
    lexical = _lexical_channel()
    # The typo tier runs *before* the vector gate: it only fires when the
    # exact channel came back nearly empty, and its corrected term is real
    # lexical evidence the gate has to see — otherwise a typo query pays
    # the hashed matvec and still ranks on the corrected lexical hit.
    tri = []
    if use_bm25 and len(lexical) < 3 and bm25_text:
        tri = store.bm25_typo(bm25_text, min(pool, 25))
    # A pure miss discards hashed matches. Wait for the remaining evidence
    # before doing the matrix scan in that case, while keeping real semantic
    # search parallel with fuzzy retrieval.
    defer_hash = use_bm25 and not lexical and not tri and not getattr(embedder, "semantic", False)
    semantic = [] if defer_hash else _vector_channel(lexical, tri)
    fuzzy = fuzzy_future.result() if fuzzy_future is not None else []
    regex_rows = []
    if parsed.regexes:
        regex_rows = store.regex_chunks("|".join(f"(?:{r})" for r in parsed.regexes), pool * 2)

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
    eager = deferred_snippets is None or bool(phrases) or len(lexical) + len(semantic) < 100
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
    regex_chunk_rows = {}
    for row in regex_rows:
        regex_chunk_rows.setdefault(int(row["file_id"]), row)
    regex_files = list(regex_chunk_rows)
    chunk_rows.update(regex_chunk_rows)

    # Negative `re:` / `content:` filters must reject files by their text, not
    # just their path. The same guarded chunk scanner the positive regex uses
    # covers every chunk, so a hit in a non-best chunk still excludes the file.
    negative_files = _negative_text_ids(store, parsed, pool * 2)

    # File metadata for every candidate, including fuzzy-only files that have no
    # chunk in the pool.
    file_rows = {int(row["file_id"]): row for row in chunk_rows.values()}
    missing = {
        file_id
        for file_id in (
            *lexical_files, *tri_files, *semantic_files, *fuzzy_files_ids(fuzzy),
            *regex_files, *symbol_files,
        )
        if file_id not in file_rows
    }
    for row in store.file_rows_by_ids(missing):
        file_rows[int(row["id"])] = {
            "path": row["path"], "kind": row["kind"], "size": row["size"],
            "mtime": row["mtime"], "file_id": row["id"],
        }

    # `in:` pushdown: the scope is resolved against the in-memory path index
    # (one C-level byte scan) and out-of-scope files are dropped before fusion.
    # Without this a narrow folder burns pool slots on files `matches()` would
    # reject anyway, and a `type:`-only query inside a deep scope could miss
    # everything below rank 50.
    scope_ids: set[int] | None = None
    if parsed.in_paths:
        scope_ids = scoped_file_ids(store, parsed.in_paths)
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

    # Document-date mode: `since` also matches the date the document claims
    # for itself, so a receipt screenshotted yesterday still surfaces when it
    # is dated last March — mtime alone would have hidden it. One small query
    # over the candidate pool, not over the whole index.
    doc_date_by_id: dict[int, str] = {}
    since_iso = None
    if doc_dates and parsed.modified is not None and parsed.modified.low is not None:
        since_iso = time.strftime("%Y-%m-%d", time.localtime(parsed.modified.low))
        doc_date_by_id = store.doc_dates(file_rows)

    def allowed(file_id: int) -> bool:
        row = file_rows.get(file_id)
        if row is None:
            return False
        mtime = float(row["mtime"])
        if since is not None and mtime < since:
            return False
        skip_modified = bool(since_iso and doc_date_by_id.get(file_id, "") >= since_iso)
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
    allowed_ids = {fid for fid in file_rows if allowed(fid)} - set(negative_files)
    # Tags and collections are a set of file ids the index already knows. The
    # intersection happens here, before the facets, so the tab counts describe
    # the same set the page will show.
    scope = _tag_collection_scope(store, parsed)
    if scope is not None:
        allowed_ids &= scope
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
    fused: dict[int, float] = {}
    matched_channels: dict[int, list[str]] = {}
    for name, files in ranked.items():
        if not files:
            continue
        weight = channel_weights.get(name, 1.0)
        rank = 0
        for file_id in files:
            if file_id not in allowed_ids:
                continue
            rank += 1
            fused[file_id] = fused.get(file_id, 0.0) + weight / (k + rank)
            matched_channels.setdefault(file_id, []).append(name)

    max_rrf = sum(
        channel_weights.get(name, 1.0) / (k + 1) for name, files in ranked.items() if files
    ) or 1.0

    now = time.time()
    usage = usage if usage is not None else {}
    hits: list[Hit] = []
    snippet_terms = _snippet_terms(bm25_text or parsed.text)
    for file_id, score in fused.items():
        if phrases:
            evidence = f'{chunk_rows.get(file_id, {}).get("text", "")} {file_rows[file_id]["path"]}'
            if not all(phrase_words_in_order(evidence, phrase) for phrase in phrases):
                continue
        row = file_rows[file_id]
        chunk = chunk_rows.get(file_id)
        snippet = ""
        if file_id in symbol_best:
            snippet = symbol_snippet(symbol_best[file_id])
        elif chunk is not None:
            if "text" in chunk:
                snippet = _snippet_from_terms(chunk["text"], snippet_terms)
            elif deferred_snippets is not None:
                deferred_snippets[file_id] = chunk["id"]
        name = basename(row["path"])
        base = score / max_rrf
        hits.append(
            Hit(
                file_id=file_id,
                path=row["path"],
                kind=row["kind"],
                score=round(finalize_score(
                    base, name, row["path"], float(row["mtime"]), now,
                    usage.get(file_id, (0, 0.0)), parsed.text or parsed.name_text,
                    pinned=file_id in pinned,
                ), 6),
                snippet=snippet,
                name=name,
                ord=int(chunk_rows[file_id]["ord"]) if file_id in chunk_rows else 0,
                mtime=float(row["mtime"]),
                size=int(row["size"]),
                channels=tuple(matched_channels.get(file_id, [])),
                pinned=file_id in pinned,
                opens=int(usage.get(file_id, (0, 0.0))[0]),
                last_open=float(usage.get(file_id, (0, 0.0))[1]),
                symbol=(
                    f"{symbol_best[file_id]['kind']} {symbol_best[file_id]['name']}"
                    if file_id in symbol_best else ""
                ),
            )
        )

    images = [hit for hit in hits if hit.is_image]
    if images:
        if deferred_snippets:
            _fill_snippets(store, images, deferred_snippets, snippet_terms)
        image_meta = store.image_meta(hit.file_id for hit in images)
        for hit in images:
            if hit.file_id in image_meta:
                hit.width, hit.height, hit.phash = image_meta[hit.file_id]

    hits.sort(key=_order_key(order))
    return hits, kind_facets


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
    return hits[offset:offset + limit]


# No page cache here on purpose: every query re-ranks against the live index
# (the vector pack and name index key themselves on the file stamps), and the
# expensive sub-results — the vector matrix, the name index, the BM25
# postings — are already shared caches at the store layer.
def _fill_snippets(store, hits: Sequence[Hit], pending: dict[int, int], terms: Sequence[str]) -> None:
    selected = [(hit, pending.pop(hit.file_id)) for hit in hits if hit.file_id in pending]
    if not selected:
        return
    rows = store.chunk_rows(dict.fromkeys(chunk_id for _, chunk_id in selected))
    for hit, chunk_id in selected:
        if chunk_id in rows:
            hit.snippet = _snippet_from_terms(rows[chunk_id]["text"], terms)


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
    hits, facets = _rank(
        store, embedder, parsed, sort=resolved, parsed=parsed, usage=usage,
        doc_dates=doc_dates, fuzzy_fast=fuzzy_fast,
        deferred_snippets=deferred_snippets,
        listing_keep=(
            max(offset + limit, GROUP_WINDOW) + limit if group else offset + limit
        ) if listing and resolved in ("name", "newest") else None,
    )
    total = getattr(hits, "matched_total", len(hits))

    collapsed = 0
    if group and hits:
        window = _grouping_window(offset, limit, total)
        prefix, tail = hits[:window], hits[window:]
        # Copies can only collapse when their names also match. Avoid a DB
        # lookup for the common case where every visible result has a unique
        # name; when names repeat, hash just those candidates.
        lower_names = [hit.name.lower() for hit in prefix]
        repeated_names = Counter(lower_names)
        copy_candidates = [
            hit.file_id for hit, name in zip(prefix, lower_names) if repeated_names[name] > 1
        ]
        grouped = group_hits(
            prefix, hashes=store.sha256_for(copy_candidates)
        )
        collapsed = len(prefix) - len(grouped)
        hits = []
        for item in grouped:
            lead = item.representative
            if item.members:
                lead.group_size = item.size
                lead.group_reason = item.reason
                lead.group_members = tuple(member.file_id for member in item.members)
            hits.append(lead)
        hits.extend(tail)
        total -= collapsed

    visible = hits[offset:offset + limit]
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
    ids, matrix = store.image_index(dim=None)
    if not len(ids):
        return []
    id_list = ids.tolist()
    try:
        position = id_list.index(int(source["id"]))
    except ValueError:
        return []

    scores = matrix @ matrix[position]
    similar = scores >= SIMILAR_MIN_COSINE

    source_phash = int(source["phash"] or 0)
    if source_phash:
        phashes = _image_phashes(store)
        for index, image_id in enumerate(id_list):
            other = phashes.get(image_id, 0)
            if other and hamming(other, source_phash) <= SIMILAR_MAX_HAMMING:
                similar[index] = True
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


def _image_phashes(store: Store) -> dict[int, int]:
    rows = store.conn.execute("SELECT id, phash FROM images").fetchall()
    return {int(row["id"]): int(row["phash"] or 0) for row in rows}


def visual_text_search(store: Store, visual, query: str, limit: int = 12) -> list[ImageHit]:
    """Text-to-image search. Only CLIP has a text encoder; layout features do not."""
    encoder = getattr(visual, "encode_text", None)
    if encoder is None:
        return []
    vector = encoder(query)
    if vector is None:
        return []
    hits: list[ImageHit] = []
    for image_id, score in store.knn_images(vector, limit):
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
