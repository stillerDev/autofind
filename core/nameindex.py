"""In-memory name index: fuzzy file matching without touching SQLite per query.

kensaku keeps every file name in a Rust arena and matches with nucleo, which is
why it answers in ~1.3 ms over 100k files. We used to run one `SELECT` with a
bitwise AND and then build 8 000 Python row objects per query: 35 ms at 8k
files, and it gets worse linearly.

This is the same idea in numpy, taken one step further: the whole fzf-style
subsequence scorer is vectorised. Names, paths and kinds live in flat arrays
(two joined UTF-8 blobs for names and paths, a uint8 code for kinds), the
character bloom prunes the corpus in one AND, and the survivors are matched
greedily — left to right, earliest occurrence first, exactly the strategy the
Python scorer used — with one `searchsorted` per query byte over a precomputed
position table. The scores that fall out of those match positions are the same
numbers `_score` produces, so results are identical, but no Python loop sees
more than the top hits. The worst case stopped being a worst case: a query
that matches nothing over 100k names costs the same couple of milliseconds as
one that fills the page.

Non-ASCII queries keep the Python scorer (byte-level greedy is only
equivalent to character-level greedy for ASCII needles), capped as before.

The index is rebuilt when the database file (or its WAL) changes, so a running
UI server picks up an index run without a restart.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
import time
from array import array
from collections.abc import Iterable, Sequence
from io import BytesIO
from itertools import chain, islice
from pathlib import Path

from . import store_generation
from .lazynp import np
from .store import char_mask

# Beyond this many survivors the Python scorer (non-ASCII fallback) sets the
# latency. The survivors are the newest ones, which is the tie-break the
# ranking wants anyway. The vectorised path never caps: its cost is a
# searchsorted per query byte over the survivors, linear and small.
HARD_CAP = 20_000

# Bytes that make the character after them read as a word start. Stored as
# plain bytes and turned into a numpy array at call time: a module-level
# `np.frombuffer(...)` would import numpy on every cold CLI start.
BOUNDARY_CHARS = b" ._-("

# Byte values the match-position table covers: every printable ASCII byte.
# The greedy walk matches query bytes against positions of the same byte in
# the names' UTF-8 blobs, and a byte-level greedy equals the char-level one
# exactly while the query is ASCII (every ASCII byte is its own char, and an
# ASCII query can only match ASCII bytes of a name). Extending the table from
# 36 letters to all 95 printable bytes is what lets `budget review` or
# `readme_00001234` take the vectorised path instead of a 20k-row Python loop.
ALPHABET_BYTES = bytes(range(0x20, 0x7F))
ALPHABET_FIRST = 0x20
ALPHA_TILE_MIN_BYTES = 2 * 1024 * 1024
ALPHA_TILE_BYTES = 512 * 1024
ALPHA_LOW_MEMORY_TILE_BYTES = 64 * 1024
NAME_AUTO_STREAM_MIN_FILES = 200_000
_NAME_SORT_PREFIX_MIN = 131_072
_NAME_SORT_TILE = 32_768
_NEWEST_SORT_TILE_MIN = 131_072
# Query bytes outside the table (control chars, non-ASCII) take the Python
# scorer, exactly like before.
ALPHABET_CHARS = frozenset(chr(code) for code in range(0x20, 0x7F))
# Bumped whenever the alpha table's byte range changes: a sidecar saved under
# a different table must not be read by code whose column math assumes this one.
SCOPE_ORDER_BUILD_BUDGET = 64 * 1024 * 1024
_SCOPE_PACK_MIN_FILES = 65_536
_SCOPE_PACK_MAX_BYTES = 32 * 1024 * 1024
_SCOPE_PACK_TILE_BYTES = 256 * 1024

def _whole_key_tiles(edges, count: int) -> Iterable[tuple[int, int]]:
    """Coalesce adjacent complete equal-key groups into bounded sort spans."""
    start = 0
    while start < count:
        edge = int(np.searchsorted(edges, start + _NAME_SORT_TILE, side="right")) - 1
        if edge < 0 or int(edges[edge]) <= start:
            edge += 1
        end = int(edges[edge])
        yield start, end
        start = end


def _name_order_bounded(lower_array, path_array, offsets, path_offsets) -> array:
    """Stable exact name/path ordering with bounded temporary Python keys.

    A 16-byte zero-padded prefix is monotone in byte-string order; keys with
    an equal prefix (including embedded/trailing NULs) are never split. The
    full original byte comparator still resolves every name/path tie.
    """
    lower, paths = memoryview(lower_array), memoryview(path_array)
    count = len(offsets) - 1

    def key(i: int) -> tuple[bytes, bytes]:
        return (bytes(lower[offsets[i]:offsets[i + 1]]).rstrip(b"\x00"),
                bytes(paths[path_offsets[i]:path_offsets[i + 1]]).rstrip(b"\x00"))

    if count < _NAME_SORT_PREFIX_MIN:
        return array("I", sorted(range(count), key=key))
    # Avoid an extra O(n) prefix pass when names share one long prefix (or
    # the same basename across many folders). A sample only selects a sort
    # strategy; it never nominates, removes or ranks any row.
    def prefix_at(i: int) -> bytes:
        start = int(offsets[i])
        return bytes(lower[start:min(int(offsets[i + 1]), start + 16)]).ljust(16, b"\x00")

    first_prefix = prefix_at(0)
    if all(prefix_at(i) == first_prefix for i in range(0, count, max(1, count // 1024))):
        return array("I", sorted(range(count), key=key))
    starts = offsets[:-1]
    lengths = offsets[1:] - starts
    prefixes = np.zeros((count, 16), dtype=np.uint8)
    for i in range(16):
        valid = lengths > i
        if not valid.any():
            break
        if valid.all():
            prefixes[:, i] = lower_array[starts + i]
        else:
            prefixes[valid, i] = lower_array[starts[valid] + i]
    # Two big-endian integers are exactly the lexicographic 16-byte key.
    packed = prefixes.view(">u8").reshape(count, 2)
    ordered = np.lexsort((packed[:, 1], packed[:, 0]))
    a, b = packed[ordered].T
    edges = np.r_[np.flatnonzero((a[1:] != a[:-1]) | (b[1:] != b[:-1])) + 1, count]
    del prefixes, packed, a, b, lengths, valid
    result = array("I")
    # An unusually large identical-prefix group goes through one legacy sort;
    # its members cannot be divided without comparing full keys.
    for start, end in _whole_key_tiles(edges, count):
        result.extend(sorted(map(int, ordered[start:end]), key=key))
    return result


def _packed_scope_order(blob, offsets) -> np.ndarray | None:
    """Stable exact path-byte order without one Python bytes key per file.

    Pack bounded short records into fixed-width zero-padded rows. The final
    length key resolves padding collisions (e.g. b"a" vs b"a\x00"). Numeric
    big-endian chunks provide byte lexicographic order, independent of NumPy
    string comparison rules. Long or oversized inputs retain the old sort.
    """
    count = len(offsets) - 1
    if count < _SCOPE_PACK_MIN_FILES or count <= 0:
        return None
    starts = offsets[:-1]
    lengths = offsets[1:] - starts - 1  # exclude exactly the record delimiter
    shortest, longest = int(lengths.min()), int(lengths.max())
    if shortest < 0 or longest > 192 or offsets[0] < 0 or offsets[-1] > len(blob):
        return None
    skip_cap = (min(64, shortest) // 8) * 8
    if count * max(8, ((longest - skip_cap + 7) // 8) * 8) > _SCOPE_PACK_MAX_BYTES:
        return None  # even the longest permitted shared prefix cannot fit
    # Remove only a prefix verified against *every* record, not a sample.
    # The common root directory often accounts for a large fraction of keys.
    common = 0
    for i in range(skip_cap):
        if np.any(blob[starts + i] != blob[int(starts[0]) + i]):
            break
        common = i + 1
    common = (common // 8) * 8
    if common:
        starts = starts + common
        lengths = lengths - common
    width = max(8, ((longest - common + 7) // 8) * 8)
    if count * width > _SCOPE_PACK_MAX_BYTES:
        return None
    keys = np.zeros((count, width), dtype=np.uint8)
    columns = np.arange(width, dtype=np.int64)
    tile = max(1, _SCOPE_PACK_TILE_BYTES // width)
    safe = len(blob) - 1
    for start in range(0, count, tile):
        end = min(start + tile, count)
        valid = columns[None, :] < lengths[start:end, None]
        positions = starts[start:end, None] + columns[None, :]
        np.minimum(positions, safe, out=positions)
        block = blob[positions]
        block[~valid] = 0
        keys[start:end] = block
    packed = keys.view(">u8").reshape(count, width // 8)
    order = np.lexsort((lengths, *(packed[:, j] for j in range(packed.shape[1] - 1, -1, -1))))
    return order.astype(np.int32, copy=False)


def scope_index_enabled() -> bool:
    return os.environ.get("AUTOFIND_SCOPE_INDEX", "0").strip().lower() in {"1", "true", "yes", "on"}


def bounded_name_memory_enabled() -> bool:
    """Experimental profile: keep listing keys and fuzzy worksets bounded."""
    return os.environ.get("AUTOFIND_BOUNDED_NAME_MEMORY", "0") == "1"


def streaming_name_build_enabled(count: int | None = None) -> bool:
    """Choose bounded cold builds for large corpora; explicit choices win."""
    mode = os.environ.get("AUTOFIND_STREAM_NAME_BUILD", "auto")
    if mode == "auto":
        return count is not None and count >= NAME_AUTO_STREAM_MIN_FILES
    return mode == "1"


ALPHA_VERSION = 3  # v3: blobs carry the trailing NUL that closes the last record


def subsequence_score(query: str, name: str) -> float | None:
    """fzf-style score: None when `query` is not a subsequence of `name`.

    Contiguous runs and word starts are what the eye reads as "the same word",
    so they score far above scattered characters. A literal substring is the
    strongest signal and gets its own branch.
    """
    return _score(query.strip().lower(), name.lower())


def _score(needle: str, hay: str) -> float | None:
    """`_score` on pre-lowered strings: the scorer runs once per survivor and
    lower() on 100k names per query would cost more than the match itself."""
    if not needle:
        return None
    position = hay.find(needle)
    if position != -1:
        score = 120.0
        if position == 0:
            score += 40.0
        elif hay[position - 1] in " ._-(":
            score += 20.0
        # Shorter names mean the match is a bigger share of the name.
        score += 30.0 * (len(needle) / max(len(hay), 1))
        return score

    # str.find advances directly to the next matched character in C.
    # Preserve the greedy subsequence and the addition order, but do not
    # walk every skipped codepoint in Python (especially long Unicode names).
    score = 0.0
    run = 0
    previous = -1
    length = len(needle)
    for ch in needle:
        position = hay.find(ch, previous + 1)
        if position < 0:
            return None
        run = run + 1 if position == previous + 1 else 1
        score += 6.0 + 2.0 * run
        if position == 0 or hay[position - 1] in " ._-(":
            score += 8.0
        previous = position
    # Every skipped character is a small penalty, so "app" prefers App.tsx.
    return max(score - 0.4 * (len(hay) - length), 1.0)


def _tiled_alpha_table(flat: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Stable per-byte positions, using bounded sorting and integer scratch."""
    # Count every byte in bounded tiles; no int64 conversion of the entire
    # string buffer. Ignore NUL and non-ASCII bytes exactly as before.
    chunk_size = (ALPHA_LOW_MEMORY_TILE_BYTES
                  if os.environ.get("AUTOFIND_BOUNDED_NAME_BUILD_PEAK", "0") == "1"
                  else ALPHA_TILE_BYTES)
    counts = np.zeros(256, dtype=np.int64)
    for start in range(0, len(flat), chunk_size):
        counts += np.bincount(flat[start:start + chunk_size], minlength=256)
    starts = np.concatenate(([0], np.cumsum(
        counts[ALPHABET_FIRST:ALPHABET_FIRST + len(ALPHABET_BYTES)]
    ))).astype(np.int64, copy=False)
    alpha = np.empty(int(starts[-1]), dtype=np.int32)
    written = starts[:-1].copy()
    for start in range(0, len(flat), chunk_size):
        tile = flat[start:start + chunk_size]
        known = (tile >= ALPHABET_FIRST) & (tile < ALPHABET_FIRST + len(ALPHABET_BYTES))
        where = np.flatnonzero(known).astype(np.int32, copy=False)
        values = tile[where]
        order = np.argsort(values, kind="stable")
        positions = where[order] + start
        counts_tile = np.bincount(values - ALPHABET_FIRST, minlength=len(ALPHABET_BYTES))
        tile_edges = np.concatenate(([0], np.cumsum(counts_tile)))
        for column in np.flatnonzero(counts_tile):
            target = written[column]
            end = target + counts_tile[column]
            alpha[target:end] = positions[tile_edges[column]:tile_edges[column + 1]]
            written[column] = end
    return starts, alpha


class NameIndex:
    """Parallel arrays over every file: ids, blooms, blobs and metadata.

    Strings are not kept as Python objects. Three joined UTF-8 blobs (lowered
    names, original-case names, full paths — plus a lowered copy of the paths
    for scope queries) with int64 offset tables replace the string lists the
    index used to hold; decoding happens per answer, not per entry. Kinds are
    a uint8 code over a tiny vocabulary. The `names` / `lowered` / `paths` /
    `kinds` attributes are lazy decoded views kept so older call sites keep
    working — touching one materialises it for the lifetime of the index, so
    hot loops use the `name(i)` / `lower(i)` / `path(i)` / `kind(i)` accessors.

    For the vectorised scorer the index also carries, per alphabet byte, the
    sorted positions of that byte in the lowered-name blob. That table is what
    turns a subsequence match into one `searchsorted` per query byte.
    """

    __slots__ = (
        "_blob_views",
        "_fast_slice",
        "_kinds_view",
        "_lowered_view",
        "_name_order",
        "_names_view",
        "_newest_order",
        "_newest_times",
        "_paths_view",
        "_scope_lock",
        "_scope_order",
        "alpha_positions",
        "alpha_starts",
        "blob",
        "blob_array",
        "build_seconds",
        "ids",
        "kind_codes",
        "kind_vocab",
        "masks",
        "mtimes",
        "name_blob",
        "name_blob_array",
        "name_chars",
        "name_len",
        "name_offsets",
        "offsets",
        "path_blob",
        "path_blob_array",
        "path_lower_array",
        "path_lower_blob",
        "path_lower_offsets",
        "path_offsets",
        "sizes",
    )

    def __init__(
        self,
        ids: np.ndarray,
        masks: np.ndarray,
        names: Sequence[str],
        lowered: Sequence[str],
        paths: Sequence[str],
        kinds: Sequence[str],
        sizes: np.ndarray,
        mtimes: np.ndarray,
        build_seconds: float = 0.0,
    ) -> None:
        self.ids = ids
        self.masks = masks
        self.sizes = sizes
        self.mtimes = mtimes
        self.build_seconds = build_seconds
        self._names_view = None
        self._name_order = None
        self._newest_order = None
        self._newest_times = None
        self._lowered_view = None
        self._paths_view = None
        self._scope_order = None
        self._scope_lock = threading.Lock()
        self._kinds_view = None
        self._blob_views: dict[int, tuple[object, memoryview]] = {}
        self._fast_slice = os.environ.get("AUTOFIND_FAST_NAME_SLICE", "0") == "1"

        count = len(ids)

        def joined_offsets(lengths: list[int]) -> np.ndarray:
            """Offsets into a NUL-joined blob: offsets[i] is where item i
            starts (every item is followed by one separator), so a slice to
            offsets[i+1] ends on the separator and the accessors strip it.
            This keeps `_literal`'s original offset math untouched."""
            starts = np.zeros(count + 1, dtype=np.int64)
            if count:
                np.cumsum(
                    np.array([length + 1 for length in lengths], dtype=np.int64),
                    out=starts[1:],
                )
            return starts

        def joined_blob(parts: list[bytes]) -> bytes:
            # `join` writes only count-1 separators; offsets budget count.
            # The trailing NUL closes the final record so offsets[-1] is a
            # valid end index instead of one past the buffer.
            return b"\x00".join(parts) + (b"\x00" if parts else b"")

        # Lowered names: one byte buffer with NUL separators, so a literal-
        # substring query is a single C-level scan over contiguous memory
        # instead of 100k `in` tests in Python.
        encoded_lower = [name.encode("utf-8", "surrogatepass") for name in lowered]
        self.blob = joined_blob(encoded_lower)
        self.blob_array = np.frombuffer(self.blob, dtype=np.uint8)
        self.name_len = np.array([len(item) for item in encoded_lower], dtype=np.int32)
        # Char count for the skip penalty: the Python scorer measured len() in
        # characters, which differs from bytes once Cyrillic shows up.
        self.name_chars = np.array([len(item) for item in lowered], dtype=np.int32)
        self.offsets = joined_offsets([len(item) for item in encoded_lower])
        del encoded_lower

        # Original-case names, own blob (lower() can change byte lengths, so
        # the lowered offsets are not reusable).
        encoded_names = [name.encode("utf-8", "surrogatepass") for name in names]
        self.name_blob = joined_blob(encoded_names)
        self.name_blob_array = np.frombuffer(self.name_blob, dtype=np.uint8)
        self.name_offsets = joined_offsets([len(item) for item in encoded_names])
        del encoded_names

        # Full paths, same treatment, plus a lowered copy for scope queries
        # (`in:`): the vectorised prefix check must see exactly what the old
        # per-path `path.lower().startswith()` loop saw. Paths are the largest
        # string in the index — the reason the flat layout matters at 500k+.
        encoded_paths = [path.encode("utf-8", "surrogatepass") for path in paths]
        self.path_blob = joined_blob(encoded_paths)
        self.path_blob_array = np.frombuffer(self.path_blob, dtype=np.uint8)
        self.path_offsets = joined_offsets([len(item) for item in encoded_paths])
        del encoded_paths

        encoded_paths_lower = [
            path.lower().encode("utf-8", "surrogatepass") for path in paths
        ]
        self.path_lower_blob = joined_blob(encoded_paths_lower)
        self.path_lower_array = np.frombuffer(self.path_lower_blob, dtype=np.uint8)
        self.path_lower_offsets = joined_offsets(
            [len(item) for item in encoded_paths_lower]
        )
        del encoded_paths_lower

        # Kinds repeat to a handful of values: a uint8 code over a tiny
        # vocabulary costs 100k bytes where a string list cost pointers.
        self.kind_vocab: list[str] = []
        self.kind_codes = np.zeros(count, dtype=np.uint8)
        seen: dict[str, int] = {}
        for position, kind in enumerate(kinds):
            code = seen.get(kind)
            if code is None:
                code = len(self.kind_vocab)
                seen[kind] = code
                self.kind_vocab.append(kind)
            self.kind_codes[position] = code

        # Sorted positions of every printable-ASCII byte inside the lowered-
        # name blob — the backbone of the vectorised subsequence match. One
        # stable argsort over the whole blob instead of one scan per byte
        # value: 95 scans at 100k names measured ~120 ms, the sort ~35 ms.
        flat = np.asarray(self.blob_array, dtype=np.uint8).ravel()
        if len(flat) >= ALPHA_TILE_MIN_BYTES:
            self.alpha_starts, self.alpha_positions = _tiled_alpha_table(flat)
            return
        known = (flat >= ALPHABET_FIRST) & (flat < ALPHABET_FIRST + len(ALPHABET_BYTES))
        where = np.flatnonzero(known).astype(np.int32, copy=False)
        values = flat[where]
        order = np.argsort(values, kind="stable")
        self.alpha_positions = where[order].astype(np.int32, copy=False)
        # bincount over table columns, not raw byte codes: alpha_starts is
        # indexed by column (byte - ALPHABET_FIRST) everywhere else.
        counts = np.bincount(values - ALPHABET_FIRST, minlength=len(ALPHABET_BYTES))
        self.alpha_starts = np.concatenate(
            ([0], np.cumsum(counts))
        ).astype(np.int64, copy=False)

    def __len__(self) -> int:
        return int(self.ids.shape[0])

    # ------------------------------------------------------- disk persistence

    SIDE_SUFFIX = ".nameidx"

    @staticmethod
    def _bin_suffix(stamps) -> str:
        """A hashable name for the companion file, identical on both sides.

        repr() cannot do this: the savers' tuple holds ints and the loader's
        comes back from a float64 npz (100000 vs 100000.0), which hashed to a
        different file name and silently forced a full RAM rebuild."""
        parts = []
        for index, value in enumerate(stamps):
            parts.append(str(int(value)) if index < 2 else f"{float(value):.6f}")
        # A file name, not a digest: `usedforsecurity=False` states that, and
        # keeps a FIPS-mode build from refusing to name its own sidecar.
        return hashlib.sha1("|".join(parts).encode(), usedforsecurity=False).hexdigest()[:10]

    def save_sidecar(self, path, stamps: tuple[int, ...] | tuple[int, int, float, float, int]) -> None:
        """Persist every build product to `<db>.nameidx` so the next process
        can `np.load` it instead of re-encoding 100k rows (~450 ms). Best
        effort by design: a failed save just costs the next process a rebuild.

        Compressed: the payload is mostly path and name text, so `savez`
        shrank 8.2 MB to 1.6 MB on the benchmark corpus for ~200 ms of
        one-time CPU at save and ~10 ms extra per load. The cold CLI never
        loads it (it uses the SQL scan), so only a server's first fuzzy query
        pays the load.
        """
        # The mmapped companion file `.nameidx.<fingerprint>.bin` carries the
        # four text blobs AND every numeric array raw: both stay file-backed
        # instead of becoming ~40 MB of private RAM. The fingerprint is part
        # of the name on purpose: a server holding a mapping of the previous
        # file must never collide with the rewrite of a reindexed one (Windows
        # refuses or truncates a write over a live mapping), so a rebuild
        # writes a new file and the loader reads the one its npz names.
        NUMERIC_ORDER = (
            ("ids", self.ids), ("masks", self.masks), ("sizes", self.sizes),
            ("mtimes", self.mtimes), ("name_len", self.name_len),
            ("name_chars", self.name_chars), ("offsets", self.offsets),
            ("name_offsets", self.name_offsets), ("path_offsets", self.path_offsets),
            ("path_lower_offsets", self.path_lower_offsets),
            ("kind_codes", self.kind_codes), ("alpha_starts", self.alpha_starts),
            ("alpha_positions", self.alpha_positions),
        )
        blob_sizes = np.array(
            [len(self.blob_array), len(self.name_blob_array),
             len(self.path_blob_array), len(self.path_lower_array)],
            dtype=np.int64,
        )
        numeric_sizes = np.array([arr.nbytes for _, arr in NUMERIC_ORDER], dtype=np.int64)
        payload = {
            "kind_vocab": np.array(self.kind_vocab, dtype=np.str_),
            "bin_sizes": blob_sizes,
            "numeric_sizes": numeric_sizes,
            "numeric_order": np.array([name for name, _ in NUMERIC_ORDER], dtype=np.str_),
            "stamps": np.array(stamps, dtype=np.float64),
            "build_seconds": np.array([self.build_seconds], dtype=np.float64),
            # The alpha tables' byte range is part of the sidecar contract: an
            # older table (36 letters) indexed by the newer code's column math
            # would silently return wrong matches, so the loader refuses it.
            "alpha_version": np.array([ALPHA_VERSION], dtype=np.int64),
        }
        # Written straight to the final path: on Windows a just-closed file can
        # stay locked for a while by antivirus scans, which made the classic
        # tmp-then-replace dance fail repeatedly. A torn write here is safe —
        # the loader validates the files and falls back to a rebuild.
        suffix = self._bin_suffix(stamps)
        bin_path = Path(str(path) + "." + suffix + ".bin")
        # The fingerprint is in the file name, so every reindex writes a new
        # companion; sweep the predecessors or dead bins pile up forever (and
        # a transfer would ship them all).
        for stale in path.parent.glob(path.name + ".*.bin"):
            if stale != bin_path:
                try:
                    stale.unlink()
                except OSError:
                    pass
        with open(bin_path, "wb") as fh:
            fh.write(memoryview(self.blob_array).cast("B"))
            fh.write(memoryview(self.name_blob_array).cast("B"))
            fh.write(memoryview(self.path_blob_array).cast("B"))
            fh.write(memoryview(self.path_lower_array).cast("B"))
            for _, arr in NUMERIC_ORDER:
                fh.write(memoryview(np.ascontiguousarray(arr)).cast("B"))
        with open(path, "wb") as fh:
            np.savez_compressed(fh, **payload)

    @classmethod
    def from_arrays(cls, arrays: dict, build_seconds: float = 0.0,
                    blobs: tuple | None = None) -> NameIndex:
        """Rebuild from a sidecar's payloads. `blobs`, when given, are the four
        uint8 views of the mmapped `.nameidx.bin` companion file: the text
        stays file-backed instead of becoming ~25 MB of private RAM. Without
        them the blobs are materialised from the payload arrays (the legacy
        npz layout, which shipped them compressed)."""
        index = cls.__new__(cls)
        index.ids = arrays["ids"]
        index.masks = arrays["masks"]
        index.sizes = arrays["sizes"]
        index.mtimes = arrays["mtimes"]
        index.build_seconds = build_seconds
        index._names_view = None
        index._name_order = None
        index._newest_order = None
        index._newest_times = None
        index._lowered_view = None
        index._paths_view = None
        index._scope_order = None
        index._scope_lock = threading.Lock()
        index._kinds_view = None
        index._blob_views: dict[int, tuple[object, memoryview]] = {}
        index._fast_slice = os.environ.get("AUTOFIND_FAST_NAME_SLICE", "0") == "1"
        if blobs is not None:
            index.blob, index.name_blob, index.path_blob, index.path_lower_blob = blobs
            index.blob_array = index.blob
            index.name_blob_array = index.name_blob
            index.path_blob_array = index.path_blob
            index.path_lower_array = index.path_lower_blob
        else:
            index.blob = np.asarray(arrays["blob"], dtype=np.uint8)
            index.blob_array = index.blob
            index.name_blob = np.asarray(arrays["name_blob"], dtype=np.uint8)
            index.name_blob_array = index.name_blob
            index.path_blob = np.asarray(arrays["path_blob"], dtype=np.uint8)
            index.path_blob_array = index.path_blob
            index.path_lower_blob = np.asarray(arrays["path_lower_blob"], dtype=np.uint8)
            index.path_lower_array = index.path_lower_blob
        index.name_len = arrays["name_len"]
        index.name_chars = arrays["name_chars"]
        index.offsets = arrays["offsets"]
        index.name_offsets = arrays["name_offsets"]
        index.path_offsets = arrays["path_offsets"]
        index.path_lower_offsets = arrays["path_lower_offsets"]
        index.kind_vocab = [str(k) for k in arrays["kind_vocab"].tolist()]
        index.kind_codes = arrays["kind_codes"]
        index.alpha_starts = arrays["alpha_starts"]
        index.alpha_positions = arrays["alpha_positions"]
        return index

    # -------------------------------------------------------------- accessors

    def _slice(self, buf, start: int, end: int) -> bytes:
        """One record out of a blob. The blobs are uint8 arrays (mmapped when
        they came from the sidecar companion), so the slice is copied into
        bytes first — a record is tens of bytes, never the blob."""
        if self._fast_slice:
            # Slicing a NumPy memmap allocates a view object and runs its
            # finalizer for every record. A cached memoryview reads the same
            # bytes directly and keeps the file-backed mapping unchanged.
            entry = self._blob_views.get(id(buf))
            if entry is not None and entry[0] is buf:
                return entry[1][start:end].tobytes().rstrip(b"\x00")
            view = memoryview(buf)
            if view.ndim == 1 and view.c_contiguous and view.format == "B":
                self._blob_views[id(buf)] = (buf, view)
                return view[start:end].tobytes().rstrip(b"\x00")
        return bytes(buf[start:end]).rstrip(b"\x00")

    def name(self, position: int) -> str:
        return self._slice(
            self.name_blob, self.name_offsets[position], self.name_offsets[position + 1]
        ).decode("utf-8", "surrogatepass")

    def lower(self, position: int) -> str:
        return self._slice(
            self.blob, self.offsets[position], self.offsets[position + 1]
        ).decode("utf-8", "surrogatepass")

    def path(self, position: int) -> str:
        return self._slice(
            self.path_blob, self.path_offsets[position], self.path_offsets[position + 1]
        ).decode("utf-8", "surrogatepass")

    def kind(self, position: int) -> str:
        return self.kind_vocab[self.kind_codes[position]]

    # Lazy decoded views: compatibility for call sites that iterate a column.
    @property
    def names(self) -> list[str]:
        if self._names_view is None:
            self._names_view = [self.name(i) for i in range(len(self))]
        return self._names_view

    @property
    def lowered(self) -> list[str]:
        if self._lowered_view is None:
            self._lowered_view = [self.lower(i) for i in range(len(self))]
        return self._lowered_view

    @property
    def paths(self) -> list[str]:
        if self._paths_view is None:
            self._paths_view = [self.path(i) for i in range(len(self))]
        return self._paths_view

    @property
    def name_order(self) -> Sequence[int]:
        """Positions in the exact order used by ``sort:name`` listings.

        The file index is immutable for its lifetime, so paying for this sort
        once lets filter-only name listings avoid sorting every matching Hit
        on every request.  The tie-break matches ``_order_key("name")``.
        """
        if self._name_order is None:
            if bounded_name_memory_enabled():
                # UTF-8 (including surrogatepass) preserves Unicode
                # code-point order. Compare transient byte keys directly:
                # no ndarray slice object or permanently decoded copies.
                self._name_order = _name_order_bounded(
                    self.blob_array, self.path_blob_array, self.offsets, self.path_offsets
                )
            else:
                names, paths = self.names, self.paths
                self._name_order = array(
                    "I", sorted(range(len(self)), key=lambda i: (names[i].lower(), paths[i]))
                )
        return self._name_order

    @property
    def newest_order(self) -> Sequence[int]:
        """Positions in the exact order used by newest-first listings."""
        if self._newest_order is None:
            if bounded_name_memory_enabled() and np.isfinite(self.mtimes).all():
                # Stable time sort, then resolve only exact timestamp ties by
                # the original case-sensitive Unicode path comparator.
                positions = np.argsort(-self.mtimes, kind="stable")
                times = self.mtimes[positions]
                equal = times[1:] == times[:-1]
                if equal.any():
                    # Group consecutive equal edges into disjoint row ranges.
                    changes = np.flatnonzero(np.diff(np.r_[False, equal, False]))
                    paths, offsets = memoryview(self.path_blob_array), self.path_offsets

                    def path_key(i: int) -> bytes:
                        return bytes(paths[offsets[i]:offsets[i + 1]]).rstrip(b"\x00")

                    # Many tiny tie groups (e.g. extracted archive entries)
                    # favour a single sort over thousands of Python calls.
                    if len(changes) > max(2, len(self) // 16):
                        if len(self) >= _NEWEST_SORT_TILE_MIN:
                            # Numeric ordering is already stable. Never split
                            # an equal-mtime group across tiles; sorting each
                            # complete span uses exactly the legacy comparator.
                            # A large single tie group may need a full sort.
                            edges = np.r_[np.flatnonzero(~equal) + 1, len(self)]
                            for start, end in _whole_key_tiles(edges, len(self)):
                                positions[start:end] = sorted(
                                    map(int, positions[start:end]),
                                    key=lambda i: (-self.mtimes[i], path_key(i)),
                                )
                        else:
                            positions = np.asarray(sorted(
                                range(len(self)), key=lambda i: (-self.mtimes[i], path_key(i))
                            ), dtype=np.uint32)
                    else:
                        for lo, hi in zip(changes[::2], changes[1::2]):
                            positions[lo:hi + 1] = sorted(
                                positions[lo:hi + 1], key=lambda i: path_key(int(i))
                            )
                self._newest_order = array("I", positions.astype(np.uint32, copy=False).tobytes())
            elif bounded_name_memory_enabled():
                self._newest_order = array(
                    "I", sorted(range(len(self)), key=lambda i: (-self.mtimes[i], self.path(i)))
                )
            else:
                paths = self.paths
                self._newest_order = array(
                    "I", sorted(range(len(self)), key=lambda i: (-self.mtimes[i], paths[i]))
                )
        return self._newest_order

    @property
    def newest_times(self) -> np.ndarray:
        """Modification times aligned with ``newest_order`` for range queries."""
        if self._newest_times is None:
            positions = np.frombuffer(self.newest_order, dtype=np.uint32)
            self._newest_times = self.mtimes[positions]
        return self._newest_times

    @property
    def kinds(self) -> list[str]:
        if self._kinds_view is None:
            self._kinds_view = [
                self.kind_vocab[code] for code in self.kind_codes.tolist()
            ]
        return self._kinds_view

    @classmethod
    def from_rows(cls, rows: Sequence, build_seconds: float = 0.0) -> NameIndex:
        count = len(rows)
        ids = np.empty(count, dtype=np.int64)
        masks = np.empty(count, dtype=np.int64)
        sizes = np.empty(count, dtype=np.int64)
        mtimes = np.empty(count, dtype=np.float64)
        names: list[str] = []
        lowered: list[str] = []
        paths: list[str] = []
        kinds: list[str] = []
        for position, row in enumerate(rows):
            path = row["path"]
            name = row["name"] or _basename(path)
            ids[position] = int(row["id"])
            masks[position] = int(row["char_mask"] or 0) or char_mask(name)
            sizes[position] = int(row["size"] or 0)
            mtimes[position] = float(row["mtime"] or 0.0)
            names.append(name)
            lowered.append(name.lower())
            paths.append(path)
            kinds.append(row["kind"])
        return cls(ids, masks, names, lowered, paths, kinds, sizes, mtimes, build_seconds)

    @classmethod
    def from_row_iter(cls, rows: Iterable, build_seconds: float = 0.0,
                      *, positional: bool = False) -> NameIndex:
        """Pack a SQLite row stream without retaining row objects or strings.

        Grow four joined byte buffers and typed numeric buffers directly; no
        list of SQLite rows or four lists of encoded strings is kept. The
        resulting sidecar bytes and all array dtypes match the legacy builder.
        """
        ids, masks, sizes, mtimes = array("q"), array("q"), array("q"), array("d")
        lengths, chars, codes = array("i"), array("i"), array("B")
        low_peak = os.environ.get("AUTOFIND_BOUNDED_NAME_BUILD_PEAK", "0") == "1"
        blobs: list[bytearray | BytesIO] = [BytesIO() if low_peak else bytearray() for _ in range(4)]
        offsets = [array("q", [0]) for _ in range(4)]
        vocabulary: list[str] = []
        seen: dict[str, int] = {}
        # Positional SQLite rows avoid 7 named-column lookups and one Row
        # wrapper per file; direct callers keep the established mapping API.
        for row in rows:
            if positional:
                identifier, path, given_name, mask, kind, size, mtime = row
            else:
                identifier, path, given_name, mask, kind, size, mtime = (
                    row["id"], row["path"], row["name"], row["char_mask"],
                    row["kind"], row["size"], row["mtime"],
                )
            name = given_name or _basename(path)
            lowered = name.lower()
            ids.append(int(identifier))
            masks.append(int(mask or 0) or char_mask(name))
            sizes.append(int(size or 0))
            mtimes.append(float(mtime or 0.0))
            chars.append(len(lowered))
            encoded_lower = lowered.encode("utf-8", "surrogatepass")
            lengths.append(len(encoded_lower))
            for blob, starts, encoded in zip(blobs, offsets, (
                encoded_lower, name.encode("utf-8", "surrogatepass"),
                path.encode("utf-8", "surrogatepass"),
                path.lower().encode("utf-8", "surrogatepass"),
            )):
                if isinstance(blob, BytesIO):
                    blob.write(encoded)
                    blob.write(b"\0")
                    starts.append(blob.tell())
                else:
                    blob.extend(encoded)
                    blob.append(0)
                    starts.append(len(blob))
            code = seen.get(kind)
            if code is None:
                code = len(vocabulary)
                seen[kind] = code
                vocabulary.append(kind)
            codes.append(code)

        # Freeze buffers without retaining mutable aliases. The legacy alpha
        # table is generated in bounded chunks (an O(blob length) argsort
        # otherwise uses several simultaneous per-byte integer arrays).
        blob_arrays = []
        for i in range(len(blobs)):
            buffer = blobs[i]
            if isinstance(buffer, BytesIO):
                # CPython transfers the immutable value without an unconditional
                # full-size copy. The closed stream leaves only read-only bytes.
                blob_arrays.append(np.frombuffer(buffer.getvalue(), dtype=np.uint8))
                buffer.close()
            else:
                blob_arrays.append(np.frombuffer(bytes(buffer), dtype=np.uint8))
                blobs[i] = bytearray()
        flat = blob_arrays[0]
        starts, alpha = _tiled_alpha_table(flat)
        arrays = {
            "ids": np.frombuffer(ids, dtype=np.int64),
            "masks": np.frombuffer(masks, dtype=np.int64),
            "sizes": np.frombuffer(sizes, dtype=np.int64),
            "mtimes": np.frombuffer(mtimes, dtype=np.float64),
            "name_len": np.frombuffer(lengths, dtype=np.int32),
            "name_chars": np.frombuffer(chars, dtype=np.int32),
            "kind_codes": np.frombuffer(codes, dtype=np.uint8),
            "kind_vocab": np.array(vocabulary, dtype=np.str_),
            "alpha_starts": starts,
            "alpha_positions": alpha,
        }
        for key, buffer in zip(("offsets", "name_offsets", "path_offsets", "path_lower_offsets"), offsets):
            arrays[key] = np.frombuffer(buffer, dtype=np.int64)
        return cls.from_arrays(arrays, build_seconds=build_seconds, blobs=tuple(blob_arrays))

    # ------------------------------------------------------------------ query

    def search(self, text: str, limit: int = 50) -> list[tuple[int, float]]:
        """Rank files whose name matches `text`, best first.

        Two tiers, in the order the scorer would rank them anyway:

        1. **literal** — the query appears verbatim in the name. Found by one
           C-level regex scan over the joined blob, which is what makes the
           common case (typing a word you can see) cheap at any corpus size.
        2. **subsequence** — `rdme` for README.md. Only runs when the literal
           tier cannot fill the page, and only over bloom survivors, scored
           vectorised for ASCII queries.
        """
        needle = text.strip().lower()
        if not needle or not len(self):
            return []

        literal = self._literal(needle, limit) if len(needle) >= 2 else []
        if len(literal) >= limit:
            literal = literal[:limit]
            return [(int(self.ids[position]), score) for position, score in literal]

        taken = {position for position, _ in literal}
        rest = self._subsequence(needle, limit - len(literal), skip=taken)
        results = [(int(self.ids[position]), score) for position, score in literal] + rest

        # A free-text query with several words is tokenised by other engines
        # but used to be one opaque string here: `browser extension` never
        # matched `BROWSER_EXTENSION.md` because the separator differed. Score
        # names AND paths that contain every token, then merge with the usual
        # fuzzy result so single-word ranking is untouched.
        tokens = needle.split()
        if 2 <= len(tokens) <= 6:
            results = self._merge(results, self._all_tokens(tokens, limit), limit)
        return results

    def _merge(
        self, first: list[tuple[int, float]], second: list[tuple[int, float]], limit: int
    ) -> list[tuple[int, float]]:
        """Keep the best score per file; stable on the original order."""
        best: dict[int, float] = {}
        for file_id, score in first + second:
            if file_id not in best or score > best[file_id]:
                best[file_id] = score
        return sorted(best.items(), key=lambda item: -item[1])[:limit]

    @staticmethod
    def _literal_positions(matches, offsets) -> set[int]:
        """Map byte positions in the joined blob to file positions."""
        starts = np.fromiter(
            (match.start() for match in matches),
            dtype=np.int64,
        )
        if not len(starts):
            return set()
        return set(
            (np.searchsorted(offsets, starts, side="right") - 1).tolist()
        )

    def _token_positions(self, matches, blob, offsets, encoded: bytes) -> set[int]:
        # Optional native scan avoids creating one Python match object per
        # occurrence for dense tokens. Rare hits and absent terms keep the
        # established regex path; their probe is bounded to 1024 starts.
        if (
            len(self) < 32768 or os.environ.get("AUTOFIND_NATIVE_FUZZY") != "1"
            or b"\x00" in encoded
        ):
            return self._literal_positions(matches, offsets)
        from .native_fuzzy import literal_positions

        starts = (match.start() for match in matches)
        probe = list(islice(starts, 1024))
        if len(probe) == 1024:
            native = literal_positions(blob, offsets, encoded)
            if native is not None:
                return native
        found = np.fromiter(chain(probe, starts), dtype=np.int64)
        return set((np.searchsorted(offsets, found, side="right") - 1).tolist())

    def _all_tokens(self, tokens: Sequence[str], limit: int) -> list[tuple[int, float]]:
        """Names/paths containing every token, ranked above single-token hits."""
        names = memoryview(self.blob)
        paths = memoryview(self.path_lower_array)
        probes = []
        # If any token is absent, skip expanding the other tokens into
        # positions. Their first matches also seed the real scan on success.
        for token in tokens:
            if len(token) < 2:
                return []
            encoded = token.encode("utf-8", "surrogatepass")
            pattern = re.compile(re.escape(encoded))
            name_matches, path_matches = pattern.finditer(names), pattern.finditer(paths)
            first_name, first_path = next(name_matches, None), next(path_matches, None)
            if first_name is None and first_path is None:
                return []
            probes.append((
                chain((first_name,), name_matches) if first_name is not None else (),
                chain((first_path,), path_matches) if first_path is not None else (),
                encoded, token,
            ))

        # A query has at most six tokens in search(). Pack the two counts in
        # one byte (low nibble = name hits, high nibble = path hits). Keep
        # only the current token's sets and the exact intersection instead
        # of retaining two Python sets per token for the whole corpus.
        # The set operations remain identical, including their tie order.
        if not 1 <= len(tokens) <= 6 or limit <= 0:
            return []
        counts = np.zeros(len(self), dtype=np.uint8)
        matched: set[int] | None = None
        indexed_names = len(self) >= 32768 and os.environ.get("AUTOFIND_NATIVE_FUZZY") != "1"
        for name_matches, path_matches, encoded, token in probes:
            starts = None
            if indexed_names and 3 <= len(encoded) <= 16 and token.isascii():
                # Dense name tokens benefit from the existing ASCII position
                # table; retain the regex iterator for sparse or unsupported
                # names, and the optional native scanner unchanged.
                first = list(islice(name_matches, 1024))
                if len(first) == 1024:
                    starts = self._ascii_literal_starts(token, encoded)
                if starts is None:
                    name_matches = chain(first, name_matches)
                del first
            if starts is None:
                in_name = self._token_positions(name_matches, self.blob_array, self.offsets, encoded)
            else:
                # Non-overlapping regex and overlapping indexed nominations
                # yield the same ordered set of NUL-delimited name positions.
                in_name = set((np.searchsorted(self.offsets, starts, side="right") - 1).tolist())
            del starts
            in_path = self._token_positions(path_matches, self.path_lower_array, self.path_lower_offsets, encoded)
            union = in_name | in_path
            matched = union if matched is None else matched & union
            if not matched:
                return []
            counts[np.fromiter(in_name, dtype=np.intp, count=len(in_name))] += 1
            counts[np.fromiter(in_path, dtype=np.intp, count=len(in_path))] += 16
            del in_name, in_path, union
        assert matched is not None
        positions = np.fromiter(matched, dtype=np.intp, count=len(matched))
        packed = counts[positions]
        name_count = packed & 15
        path_count = packed >> 4
        scores = np.where(name_count == len(tokens), 200, 170) + 6 * name_count + 2 * path_count
        order = np.argsort(-scores, kind="stable")[:limit]
        return [(int(self.ids[positions[i]]), float(scores[i])) for i in order]

    def _literal(self, needle: str, limit: int) -> list[tuple[int, float]]:
        """Every name containing `needle`, ranked by the scorer's literal branch.

        Find starts with bounded indexed bytes or one C regex over the blob.
        Ranking stays in NumPy over the actual matches. The
        Python loop that used to score each hit by hand was the whole reason
        this tier was slower than the SQL scan it replaced.
        """
        try:
            encoded = needle.encode("utf-8", "surrogatepass")
        except UnicodeEncodeError:
            return []
        starts = self._ascii_literal_starts(needle, encoded)
        if starts is None:
            matches = re.finditer(re.escape(encoded), memoryview(self.blob))
            if (len(self) >= 32768 and len(encoded) == 2 and b"\x00" not in encoded
                    and encoded[0] != encoded[1]):
                # Regex non-overlap is automatic for needles with no proper
                # prefix/suffix overlap. Probe density before using bounded
                # vectorized byte comparisons; rare terms keep the regex path.
                from itertools import islice
                first_matches = np.fromiter(
                    (match.start() for match in islice(matches, 1024)), dtype=np.int64,
                )
                if len(first_matches) == 1024 and first_matches[-1] < 1024 * 128:
                    raw = self.blob_array
                    parts = []
                    end = len(raw) - len(encoded) + 1
                    for start in range(0, end, 131072):
                        stop = min(start + 131072, end)
                        # Unaligned byte pairs at even and odd starts cover
                        # every possible start without a second full mask.
                        width = stop - start
                        mask = np.empty(width, dtype=bool)
                        key = int.from_bytes(encoded, "little")
                        even = (width + 1) // 2
                        odd = width // 2
                        mask[::2] = raw[start:start+2*even].view("<u2") == key
                        mask[1::2] = raw[start+1:start+1+2*odd].view("<u2") == key
                        parts.append(np.flatnonzero(mask) + start)
                    starts = np.concatenate(parts).astype(np.int64, copy=False)
                    del parts, mask, first_matches
                elif len(first_matches) == 1024:
                    starts = np.concatenate((
                        first_matches,
                        np.fromiter((match.start() for match in matches), dtype=np.int64),
                    ))
                else:
                    starts = first_matches
            else:
                starts = np.fromiter((match.start() for match in matches), dtype=np.int64)
        if not len(starts):
            return []

        positions = np.searchsorted(self.offsets, starts, side="right") - 1
        # One file must earn at most one literal rank. `_score` uses the
        # first occurrence, and starts are already in ascending file order.
        first = np.r_[True, positions[1:] != positions[:-1]]
        positions = positions[first]
        starts = starts[first]
        offset_in_name = starts - self.offsets[positions]

        score = np.full(len(starts), 120.0)
        score += np.where(offset_in_name == 0, 40.0, 0.0)
        # Word-start bonus: the character before the hit is a separator. Look it
        # up in the same buffer instead of slicing strings one at a time.
        previous = self.blob_array[np.maximum(starts - 1, 0)]
        score += np.where(
            np.isin(previous, np.frombuffer(BOUNDARY_CHARS, dtype=np.uint8))
            & (starts > 0),
            20.0,
            0.0,
        )
        # The Python scorer measured both the query and the name in
        # characters, not bytes — the two differ the moment Cyrillic shows
        # up, and the tiers must agree with it.
        score += 30.0 * (len(needle) / np.maximum(self.name_chars[positions], 1))

        keep = max(limit * 4, 40)
        if len(score) > keep:
            shortlist = np.argpartition(-score, keep - 1)[:keep]
        else:
            shortlist = np.arange(len(score))
        order = shortlist[np.argsort(-score[shortlist])]
        return [(int(positions[i]), float(score[i])) for i in order]

    def _ascii_literal_starts(self, needle: str, encoded: bytes) -> np.ndarray | None:
        """Nominate ASCII literals from their least frequent indexed byte."""
        if (len(self) < 32768 or not 3 <= len(encoded) <= 16
                or not needle.isascii() or not ALPHABET_CHARS.issuperset(needle)
                or " " in needle or not any(97 <= byte <= 122 for byte in encoded)
                or len(set(encoded)) < 2
                or len(self.blob_array) >= (1 << 31) - len(encoded)):
            return None
        # The existing sorted byte-position tables already cover the whole
        # name blob. Every literal match must contain its rarest byte at the
        # corresponding offset, so this is an exact (not fuzzy) nomination.
        pivot = min(
            range(len(encoded)),
            key=lambda i: self.alpha_starts[encoded[i] - ALPHABET_FIRST + 1]
            - self.alpha_starts[encoded[i] - ALPHABET_FIRST],
        )
        column = encoded[pivot] - ALPHABET_FIRST
        table = self.alpha_positions[self.alpha_starts[column]:self.alpha_starts[column + 1]]
        if not len(table):
            return np.empty(0, dtype=np.int64)
        if len(table) > min(200000, len(self.blob_array) // 8):
            return None
        raw = self.blob_array
        starts = table - pivot
        starts = starts[(starts >= 0) & (starts <= len(raw) - len(encoded))]
        for i, byte in enumerate(encoded):
            if i != pivot:
                starts = starts[raw[starts + i] == byte]
                if not len(starts):
                    break
        # Overlaps cannot change a record's first occurrence: the literal
        # scorer discards later starts in that same NUL-delimited name.
        return starts.astype(np.int64, copy=False)

    def _subsequence(
        self, needle: str, limit: int, skip: set[int] | None = None
    ) -> list[tuple[int, float]]:
        if limit <= 0:
            return []
        candidates = None
        if (os.environ.get("AUTOFIND_NATIVE_FUZZY") == "1"
                and os.environ.get("AUTOFIND_FUSED_FUZZY_MASK") == "1"
                and needle.isascii() and ALPHABET_CHARS.issuperset(needle)):
            from .native_fuzzy import rank_masked

            masked = rank_masked(self, needle, char_mask(needle), skip, limit)
            if masked is not None:
                ranked, candidates = masked
                if ranked is not None:
                    return ranked
        if candidates is None:
            candidates = self._candidates(needle)
            if not len(candidates):
                return []
            if skip:
                if len(candidates) >= 256:
                    # The literal tier supplies only a small set of positions.
                    # Filter in NumPy instead of boxing every fuzzy candidate
                    # into Python ints; boolean indexing retains original order.
                    if len(skip) == 1:
                        keep = candidates != next(iter(skip))
                    else:
                        taken = np.fromiter(skip, dtype=np.intp, count=len(skip))
                        keep = ~np.isin(candidates, taken, assume_unique=True)
                else:
                    keep = np.fromiter(
                        (position not in skip for position in candidates.tolist()),
                        dtype=bool,
                        count=len(candidates),
                    )
                candidates = candidates[keep]
                if not len(candidates):
                    return []

        if not len(candidates):
            return []

        # Experimental native scorer borrows the same candidates/arrays. It
        # cannot change ranking, limits or filters; unsupported inputs fall back.
        if os.environ.get("AUTOFIND_NATIVE_FUZZY") == "1" and len(candidates) >= 256:
            from .native_fuzzy import rank_candidates

            native = rank_candidates(self, needle, candidates, limit)
            if native is not None:
                return native

        if needle.isascii() and ALPHABET_CHARS.issuperset(needle):
            positions, scores = self._vectorised_scores(needle, candidates)
            if not len(positions):
                return []
            if len(needle) == 1 and len(scores) >= 4096 and limit * 8 < len(scores):
                # Exact stable top-k: find the score cutoff, retain every
                # score strictly above it, then fill boundary ties in the
                # original candidate order before the small stable sort.
                cutoff = np.partition(scores, len(scores) - limit)[len(scores) - limit]
                better = np.flatnonzero(scores > cutoff)
                equal = np.flatnonzero(scores == cutoff)[:limit - len(better)]
                selected = np.concatenate((better, equal))
                order = selected[np.argsort(-scores[selected], kind="stable")]
            else:
                order = np.argsort(-scores, kind="stable")[:limit]
            return [
                (int(self.ids[positions[i]]), float(scores[i])) for i in order
            ]

        # Byte-level greedy is only equivalent to character-level greedy for
        # ASCII needles, so anything else goes back to the Python scorer, over
        # the capped candidate set.
        # Decode only the capped candidate set. Materialising every lowered
        # name here cost ~50-80 MiB at 1M files and stayed resident for the
        # life of the server; a record is tens of bytes, so this is cheap.
        lower = self.lower
        ids = self.ids
        scored: list[tuple[int, float]] = []
        for position in candidates.tolist():
            score = _score(needle, lower(position))
            if score is not None:
                scored.append((int(ids[position]), score))
        scored.sort(key=lambda item: -item[1])
        return scored[:limit]

    def _candidates(self, needle: str) -> np.ndarray:
        mask = char_mask(needle)
        if not mask:
            positions = np.arange(len(self))
        else:
            # One vectorised AND over the whole corpus. This is the line that
            # replaced a full table scan with a Python row object per file.
            positions = np.nonzero((self.masks & mask) == mask)[0]
        falls_back = not needle.isascii() or not ALPHABET_CHARS.issuperset(needle)
        if len(positions) > HARD_CAP and falls_back:
            # Keep the newest: an old build artifact is a worse answer than the
            # file you downloaded yesterday. Only the Python fallback needs the
            # cap — the vectorised path stays exact and uncapped.
            keep = np.argpartition(-self.mtimes[positions], HARD_CAP)[:HARD_CAP]
            positions = positions[keep]
        return positions

    def _vectorised_scores(
        self, needle: str, candidates: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Greedy subsequence match + fzf score, all in numpy, all exact.

        The Python scorer walks the name once, taking the earliest occurrence
        of each successive query character — and taking the earliest occurrence
        is the optimal strategy for subsequence existence, so the greedy walk
        both decides the match and yields the very positions the score is
        computed from. The same walk vectorises over candidates: for query
        byte b, the next match of every candidate is one `searchsorted` into
        the sorted table of b's positions in the blob, and a found position
        belongs to the candidate whenever it is still inside the candidate's
        byte range. Run bonuses, word-start bonuses and the skip penalty read
        off those positions; the numbers are identical to `_score`'s.
        """
        encoded = needle.encode("ascii", "surrogatepass")
        if len(encoded) == 1:
            return self._single_vectorised_scores(encoded[0], candidates)
        if bounded_name_memory_enabled() and len(encoded) > 1:
            return self._stream_vectorised_scores(encoded, candidates)
        starts = self.offsets[candidates].astype(np.int32)
        ends = starts + self.name_len[candidates]
        cursor = starts.copy()
        alive = np.ones(len(candidates), dtype=bool)

        match_positions = np.empty((len(encoded), len(candidates)), dtype=np.int32)
        for step, byte in enumerate(encoded):
            # The table is a contiguous ASCII range, so the column is an
            # offset, not a lookup — 95 bytes otherwise cost a scan per step.
            column = byte - ALPHABET_FIRST
            table = self.alpha_positions[
                self.alpha_starts[column]:self.alpha_starts[column + 1]
            ]
            if not len(table):
                alive[:] = False
                break
            index = np.searchsorted(table, cursor, side="left")
            over = index >= len(table)
            found = table[np.minimum(index, len(table) - 1)]
            ok = alive & ~over & (found < ends)
            match_positions[step] = np.where(ok, found, -1)
            cursor = np.where(ok, found + 1, cursor).astype(np.int32)
            alive = ok
            if not alive.any():
                break

        survivors = alive.nonzero()[0]
        if not len(survivors):
            return candidates[:0], np.empty(0, dtype=np.float64)

        picked = match_positions[:, survivors]
        score = np.zeros(len(survivors), dtype=np.float64)
        run = np.ones(len(survivors), dtype=np.int64)
        for step in range(len(encoded)):
            position = picked[step]
            score += 6.0 + 2.0 * run
            at_start = position == starts[survivors]
            previous = self.blob_array[np.maximum(position.astype(np.int64) - 1, 0)]
            score += np.where(
                at_start
                | np.isin(previous, np.frombuffer(BOUNDARY_CHARS, dtype=np.uint8)),
                8.0,
                0.0,
            )
            if step + 1 < len(encoded):
                run = np.where(picked[step + 1] == position + 1, run + 1, 1)
        # Every skipped character is a small penalty, so "app" prefers App.tsx.
        score -= 0.4 * (self.name_chars[candidates[survivors]] - len(encoded))
        score = np.maximum(score, 1.0)
        return candidates[survivors], score

    def _single_vectorised_scores(
        self, byte: int, candidates: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Exact one-byte literal scores without multi-step greedy scratch."""
        column = byte - ALPHABET_FIRST
        table = self.alpha_positions[self.alpha_starts[column]:self.alpha_starts[column + 1]]
        if not len(table):
            return candidates[:0], np.empty(0, dtype=np.float64)
        starts = self.offsets[candidates].astype(np.int32)
        ends = starts + self.name_len[candidates]
        index = np.searchsorted(table, starts, side="left")
        found = table[np.minimum(index, len(table) - 1)]
        survivors = np.nonzero((index < len(table)) & (found < ends))[0]
        if not len(survivors):
            return candidates[:0], np.empty(0, dtype=np.float64)
        selected = candidates[survivors]
        position = found[survivors]
        offset_in_name = position - starts[survivors]
        # Single characters never run the literal nomination tier, but
        # their score is its original literal formula, not a subsequence
        # penalty. Preserve the float64 operations and tie order.
        score = np.full(len(survivors), 120.0)
        score += np.where(offset_in_name == 0, 40.0, 0.0)
        previous = self.blob_array[np.maximum(position.astype(np.int64) - 1, 0)]
        score += np.where(
            (offset_in_name != 0)
            & np.isin(previous, np.frombuffer(BOUNDARY_CHARS, dtype=np.uint8)),
            20.0,
            0.0,
        )
        score += 30.0 / np.maximum(self.name_chars[selected], 1).astype(np.float64)
        return selected, score

    def _stream_vectorised_scores(
        self, encoded: bytes, candidates: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Greedy ASCII scorer with O(candidates) scratch, not O(query*rows).

        Each survivor's arithmetic follows the legacy step order. Dead rows
        never revive, so their accumulated values are irrelevant. Keep the
        same greedy positions, run bonus and word-boundary bonus.
        """
        starts = self.offsets[candidates].astype(np.int32)
        ends = starts + self.name_len[candidates]
        cursor = starts.copy()
        alive = np.ones(len(candidates), dtype=bool)
        score = np.zeros(len(candidates), dtype=np.float64)
        run = np.ones(len(candidates), dtype=np.int64)
        previous_match = starts.copy()
        boundaries = np.frombuffer(BOUNDARY_CHARS, dtype=np.uint8)
        for step, byte in enumerate(encoded):
            column = byte - ALPHABET_FIRST
            table = self.alpha_positions[
                self.alpha_starts[column]:self.alpha_starts[column + 1]
            ]
            if not len(table):
                return candidates[:0], np.empty(0, dtype=np.float64)
            index = np.searchsorted(table, cursor, side="left")
            over = index >= len(table)
            found = table[np.minimum(index, len(table) - 1)]
            alive &= ~over & (found < ends)
            if not alive.any():
                return candidates[:0], np.empty(0, dtype=np.float64)
            if step:
                run = np.where(found == previous_match + 1, run + 1, 1)
            score += 6.0 + 2.0 * run
            preceding = self.blob_array[np.maximum(found.astype(np.int64) - 1, 0)]
            score += np.where(
                (found == starts) | np.isin(preceding, boundaries), 8.0, 0.0
            )
            previous_match = found
            cursor = np.where(alive, found + 1, cursor).astype(np.int32)
        survivors = np.nonzero(alive)[0]
        selected = candidates[survivors]
        result = score[survivors]
        result -= 0.4 * (self.name_chars[selected] - len(encoded))
        return selected, np.maximum(result, 1.0)

    # ------------------------------------------------------------ path scopes

    def _scope_key(self, position: int) -> bytes:
        start = int(self.path_lower_offsets[position])
        end = int(self.path_lower_offsets[position + 1]) - 1
        return bytes(self.path_lower_array[start:end])

    def _ordered_scope_positions(self, prefixes: Sequence[str]) -> np.ndarray | None:
        # Only the int32 position order persists; the existing immutable blob
        # is the key store. Budget the transient Python sort keys/list too.
        count = len(self)
        if count < 512 or count >= 2**31 or len(self.path_lower_array) + count * 128 > SCOPE_ORDER_BUILD_BUDGET:
            return None
        if any(not prefix for prefix in prefixes):
            return np.arange(count, dtype=np.int64)
        with self._scope_lock:
            if self._scope_order is None:
                try:
                    order = _packed_scope_order(self.path_lower_array, self.path_lower_offsets)
                    self._scope_order = order if order is not None else np.asarray(
                        sorted(range(count), key=self._scope_key), dtype=np.int32
                    )
                except MemoryError:
                    return None
            order = self._scope_order

        def lower_bound(target: bytes) -> int:
            lo, hi = 0, count
            while lo < hi:
                mid = (lo + hi) // 2
                if self._scope_key(int(order[mid])) < target:
                    lo = mid + 1
                else:
                    hi = mid
            return lo

        ranges = []
        for prefix in prefixes:
            encoded = prefix.encode("utf-8", "surrogatepass")
            # Exact file name, plus both valid directory separators. Do not
            # normalize internal separators or reinterpret relative paths.
            for low, high in ((encoded, encoded + b"\x00"),
                              (encoded + b"/", encoded + b"0"),
                              (encoded + b"\\", encoded + b"]")):
                lo, hi = lower_bound(low), lower_bound(high)
                if lo < hi:
                    ranges.append((lo, hi))
        if not ranges:
            return np.empty(0, dtype=np.int64)
        merged: list[tuple[int, int]] = []
        for lo, hi in sorted(ranges):
            if merged and lo <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(hi, merged[-1][1]))
            else:
                merged.append((lo, hi))
        # Disjoint ranges bound materialized positions by corpus size. Existing
        # callers depend on unique ascending original positions.
        return np.sort(np.concatenate([order[lo:hi] for lo, hi in merged])).astype(np.int64, copy=False)

    def scope_positions(self, prefixes: Sequence[str]) -> np.ndarray:
        """Positions whose path is `prefix` itself or inside it.

        The vectorised replacement for the per-path `startswith` loop that
        `_scope_ids` used to run: one byte comparison per prefix byte over the
        lowered path blob, plus a directory-boundary check, all in C.
        """
        count = len(self)
        if not prefixes or not count:
            return np.empty(0, dtype=np.int64)
        if scope_index_enabled():
            ordered = self._ordered_scope_positions(prefixes)
            if ordered is not None:
                return ordered
        mask = np.zeros(count, dtype=bool)
        separators = np.frombuffer(b"/\\", dtype=np.uint8)
        lengths = self.path_lower_offsets[1:] - self.path_lower_offsets[:-1] - 1
        for prefix in prefixes:
            encoded = prefix.encode("utf-8", "surrogatepass")
            if not encoded:
                mask[:] = True
                continue
            length = len(encoded)
            if count >= 8192 and 8 <= length <= 4096 and b"\x00" not in encoded:
                # The ordered index is optional and may decline large
                # corpora. Scan long literal prefixes in C, then prove they
                # begin at the row boundary and end on a directory separator
                # (or exactly at the record end). Keep raw-byte fallback
                # semantics, including paths with embedded/trailing NULs.
                offsets = self.path_lower_offsets
                found = re.finditer(re.escape(encoded), memoryview(self.path_lower_array))
                while True:
                    starts = np.fromiter((m.start() for m in islice(found, 4096)), dtype=np.int64)
                    if not len(starts):
                        break
                    rows = np.searchsorted(offsets, starts, side="right") - 1
                    rows = rows[(starts == offsets[rows]) & (lengths[rows] >= length)]
                    if not len(rows):
                        continue
                    next_byte = self.path_lower_array[offsets[rows] + length]
                    valid = (lengths[rows] == length) | (next_byte == 47) | (next_byte == 92)
                    mask[rows[valid]] = True
                continue
            ok = lengths >= length
            safe = len(self.path_lower_array) - 1
            for offset, byte in enumerate(encoded):
                # Short records would index into the next one (or one past the
                # buffer for the last row); clip first, keep the `lengths` mask.
                index = np.minimum(self.path_lower_offsets[:-1] + offset, safe)
                ok &= self.path_lower_array[index] == byte
            if not ok.any():
                continue
            has_next = lengths > length
            next_byte = np.zeros(count, dtype=np.uint8)
            if has_next.any():
                index = self.path_lower_offsets[:-1] + length
                next_byte[has_next] = self.path_lower_array[
                    np.minimum(index[has_next], safe)
                ]
            ok &= (lengths == length) | np.isin(next_byte, separators)
            mask |= ok
        return np.nonzero(mask)[0]

    def extension_positions(self, extensions: Sequence[str]) -> np.ndarray:
        """Positions whose lowercased basename ends with any extension.

        Compare suffix bytes in the flat, NUL-separated name buffer. This
        keeps extension-only listings out of a Python path.lower()/rfind loop.
        """
        count = len(self)
        if not extensions or not count:
            return np.empty(0, dtype=np.int64)
        lengths = self.offsets[1:] - self.offsets[:-1] - 1
        ends = self.offsets[1:] - 1  # points at each trailing NUL
        found = np.zeros(count, dtype=bool)
        safe = len(self.blob_array) - 1
        for extension in extensions:
            encoded = extension.lower().encode("utf-8", "surrogatepass")
            if not encoded:
                continue
            matched = lengths >= len(encoded)
            if count < 32768:
                # Small corpora have cheap full-array comparisons; avoid the
                # candidate gathers and cardinality probes on their hot path.
                for offset, byte in enumerate(encoded):
                    positions = np.minimum(
                        np.maximum(ends - len(encoded) + offset, 0), safe
                    )
                    matched &= self.blob_array[positions] == byte
                found |= matched
                continue
            # The final byte is usually the most selective one (".pdf",
            # ".png", ".zip"). Once few rows remain, gather only those
            # offsets for the preceding bytes instead of scanning N rows
            # for every character of a missing or rare suffix.
            for offset in range(len(encoded) - 1, -1, -1):
                positions = np.minimum(
                    np.maximum(ends - len(encoded) + offset, 0), safe
                )
                matched &= self.blob_array[positions] == encoded[offset]
                del positions
                if not offset:
                    found |= matched
                    break
                remaining = int(np.count_nonzero(matched))
                if not remaining:
                    break
                if remaining <= max(32, count // 8):
                    rows = np.flatnonzero(matched)
                    for earlier in range(offset - 1, -1, -1):
                        indexes = np.minimum(
                            np.maximum(ends[rows] - len(encoded) + earlier, 0), safe
                        )
                        rows = rows[self.blob_array[indexes] == encoded[earlier]]
                        del indexes
                        if not len(rows):
                            break
                    found[rows] = True
                    del rows
                    break
            if found.all():
                break
        return np.nonzero(found)[0]

    # ------------------------------------------------------------- accessors

    def row(self, position: int) -> dict:
        return {
            "id": int(self.ids[position]),
            "path": self.path(position),
            "name": self.name(position),
            "kind": self.kind(position),
            "size": int(self.sizes[position]),
            "mtime": float(self.mtimes[position]),
        }

    def prefix(self, text: str, limit: int = 20) -> list[tuple[int, float]]:
        """Names that start with `text`, newest first.

        Vectorised over the lowered blob: one byte comparison per query byte,
        no Python loop over names. Kept separate from `search` because the UI
        completion popup wants a different ordering from the ranked results.
        """
        needle = text.strip().lower()
        if not needle:
            return []
        try:
            encoded = needle.encode("utf-8", "surrogatepass")
        except UnicodeEncodeError:
            return []
        ok = self.name_len >= len(encoded)
        safe = len(self.blob_array) - 1
        for offset, byte in enumerate(encoded):
            # Clip the index: a prefix longer than a short name must read the
            # last byte harmlessly, never walk off the joined blob.
            index = np.minimum(self.offsets[:-1] + offset, safe)
            ok &= self.blob_array[index] == byte
            if not ok.any():
                return []
        positions = np.nonzero(ok)[0]
        order = positions[np.argsort(-self.mtimes[positions], kind="stable")][:limit]
        return [(int(self.ids[i]), float(self.mtimes[i])) for i in order]

    def stats(self) -> dict[str, int | float]:
        return {
            "entries": len(self),
            "name_bytes": int(len(self.name_blob) + len(self.path_blob)),
            "array_bytes": int(
                self.ids.nbytes + self.masks.nbytes + self.sizes.nbytes
                + self.mtimes.nbytes + len(self.blob) + len(self.path_lower_blob)
                + self.alpha_positions.nbytes
                + (0 if self._scope_order is None else self._scope_order.nbytes)
            ),
            "build_ms": round(self.build_seconds * 1000.0, 1),
        }


def _basename(path: str) -> str:
    return path.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]


# ---------------------------------------------------------------- process cache

class _NameCache:
    """One index per database path, rebuilt when the file or its WAL changes.

    The UI opens a short-lived Store per request. Without this, every keystroke
    would reload 100k rows; with it, the first query after an index run pays the
    build and the rest are free.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key: tuple | None = None
        self._index: NameIndex | None = None
        self._verified_fp: tuple | None = None
        self._epoch = 0
        self._last_used = 0.0

    def get(self, store, loader) -> NameIndex:
        clock = store.generation_token("names") if hasattr(store, "generation_token") else None
        if clock is not None:
            key = (str(store.path), "clock", clock)
            with self._lock:
                if key == self._key and self._index is not None:
                    self._last_used = time.monotonic()
                    return self._index
                epoch = self._epoch
            index = loader()
            # Never publish a build from a different generation, or after an
            # explicit eviction/seal cleared the cache during construction.
            if store.generation_token("names") == clock:
                with self._lock:
                    if self._epoch == epoch:
                        self._key, self._index = key, index
                        self._verified_fp = None
                        self._last_used = time.monotonic()
            return index
        if store_generation.enabled() and hasattr(store, "conn") and store_generation.tracking_present(store.conn):
            # A tracked DB whose proof failed is not the same as a legacy DB.
            # Resolve current rows without trusting stale legacy cache stamps.
            return loader()
        reuse = scope_index_enabled()

        def key_now() -> tuple:
            identity = _file_identity(store.path) if reuse else None
            # Windows can keep the same WAL mtime across two quick commits.
            # SQLite data_version is reliable per connection; total_changes
            # covers this connection's own writes, a nonce covers reopen.
            try:
                nonce = getattr(store, "_name_cache_nonce", None)
                if nonce is None:
                    nonce = object()
                    store._name_cache_nonce = nonce
                token = (nonce, int(store.conn.execute("PRAGMA data_version").fetchone()[0]),
                         int(store.conn.total_changes), bool(store.conn.in_transaction))
            except (sqlite3.Error, AttributeError, TypeError, ValueError):
                token = object()  # cannot certify the same connection generation
            return (str(store.path), _stamps(store.path), identity, token)

        key = key_now()
        with self._lock:
            if key == self._key and self._index is not None:
                self._last_used = time.monotonic()
                return self._index
            old_key, old_index, old_fp = self._key, self._index, self._verified_fp
            epoch = self._epoch

        # Query history changes WAL stamps without changing names/paths. Reuse
        # only a previously verified unsealed generation on the same DB file.
        # Do not hold the cache lock while waiting for SQLite or the seal lock.
        before_fp = None
        if reuse and key[2] is not None:
            from .store import _BM25_LOCK

            with _BM25_LOCK:
                before_fp = _verified_name_fingerprint(store)
                if (before_fp is not None and before_fp == old_fp
                        and old_index is not None and old_key is not None
                        and old_key[0] == key[0] and old_key[2] == key[2]
                        and key_now() == key):
                    with self._lock:
                        if self._epoch == epoch and self._index is old_index and self._key == old_key:
                            self._key = key
                            self._last_used = time.monotonic()
                            return old_index

        index = loader()
        verified_fp = None
        publication_key = key
        if before_fp is not None:
            # Independently recheck identity, file facts and seal flag after a
            # load/build. A concurrent mutation cannot certify an old index.
            with _BM25_LOCK:
                after_fp = _verified_name_fingerprint(store)
                after_key = key_now()
                if after_fp == before_fp and after_key == key:
                    verified_fp = before_fp
                    publication_key = after_key
                # The local seal/unseal path also holds _BM25_LOCK while it
                # clears the name cache. Publish before releasing that lock.
                with self._lock:
                    if self._epoch == epoch:
                        self._key, self._index = publication_key, index
                        self._verified_fp = verified_fp
                        self._last_used = time.monotonic()
                return index
        with self._lock:
            if self._epoch == epoch:
                self._key, self._index = publication_key, index
                self._verified_fp = None
                self._last_used = time.monotonic()
        return index

    def _clear_locked(self) -> None:
        self._key = None
        self._index = None
        self._verified_fp = None
        self._epoch += 1
        self._last_used = 0.0

    def clear(self) -> None:
        with self._lock:
            self._clear_locked()

    def expire_idle_mapped(self, seconds: float) -> bool:
        """Release cache ownership of an idle verified mmap, never unmap a reader."""
        with self._lock:
            if (self._index is None or seconds <= 0 or not self._last_used
                    or time.monotonic() - self._last_used < seconds
                    or not isinstance(self._index.blob_array, np.memmap)):
                return False
            self._clear_locked()
            return True


NAME_CACHE = _NameCache()
# Tiny corpora gain little from mmap; heap arrays leave no Windows file lock.
MMAP_MIN_FILES = 4096

# Above this many files the vectorised index costs more than it saves on a
# cold start: measured at 1M rows it takes ~15 s and ~1.5 GB to build, while
# the SQL-backed scan answers the same query in ~170 ms. The app server keeps
# the index once it exists on disk; it just never builds one this large inside
# a query.
LARGE_CORPUS = 200_000


def sidecar_path(store) -> Path:
    return Path(str(store.path) + NameIndex.SIDE_SUFFIX)


def sidecar_exists(store) -> bool:
    """True when the persisted index is there.

    A store without a path (test doubles, wrapped connections) is treated as
    "ready": the caller asked for the vectorised path and nothing about the
    corpus size should quietly redirect it.
    """
    try:
        return sidecar_path(store).exists()
    except (OSError, AttributeError):
        return True


def file_count(store) -> int:
    """Rows in `file_rows`, cached per Store instance.

    COUNT(*) is ~50 ms at 1M rows, which is too much to repeat on every
    keystroke but cheap once per process.
    """
    cached = getattr(store, "_name_row_count", None)
    if cached is not None:
        return int(cached)
    try:
        count = int(store.conn.execute("SELECT COUNT(*) FROM file_rows").fetchone()[0])
    except Exception:
        count = 0
    try:
        store._name_row_count = count
    except Exception:
        pass
    return count


def _file_identity(path: Path) -> tuple[int, int] | None:
    """Filesystem identity, not merely a path which may be replaced."""
    try:
        stat = path.stat()
        return (int(stat.st_dev), int(stat.st_ino)) if stat.st_ino else None
    except (OSError, AttributeError):
        return None


def _stamps(path: Path) -> tuple[int, int]:
    values = []
    for candidate in (path, Path(str(path) + "-wal")):
        try:
            values.append(candidate.stat().st_mtime_ns)
        except OSError:
            values.append(0)
    return (values[0], values[1])


def load(store) -> NameIndex:
    """Build the index for `store`, or return the cached one."""
    return NAME_CACHE.get(store, lambda: _build(store))


def search_rows(store, text: str, limit: int = 50) -> list[tuple[int, float]]:
    """A numpy-free name scan for one-shot CLI processes.

    Importing numpy costs ~70 ms on Windows, which is most of a cold
    `autofind search`; the numpy index costs another 70-150 ms to build. The
    files table already carries a denormalised lowercased name and the same
    64-bit character bloom the vectorised path prefilter uses, so a Python pass
    over them answers the query in a few milliseconds. Only chosen before
    numpy is loaded: the app server keeps the fast in-memory index.

    The bloom filter runs *in SQLite*, not in Python: at 1M files fetching
    every row just to discard it cost ~0.9 s per query, while the same
    predicate evaluated by the engine leaves only plausible rows to fetch.
    Paths are resolved afterwards for the survivors only, because joining
    `dirs` for every row is the other half of that cost.
    """
    needle = text.strip().lower()
    if not needle or limit <= 0:
        return []
    mask = char_mask(needle)
    sql = "SELECT id, name FROM file_rows"
    params: tuple[int, ...] = ()
    if mask:
        # SQLite integers are signed 64-bit; bit 63 set would overflow the
        # binding, and two's complement keeps the bitwise AND identical.
        signed = mask - (1 << 64) if mask >= (1 << 63) else mask
        sql += " WHERE (char_mask & ?) = ?"
        params = (signed, signed)
    tokens = needle.split()
    multi = 2 <= len(tokens) <= 6
    if 2 <= len(needle) <= 6 and needle.isascii() and needle.isalnum() and limit <= 512:
        # For a non-literal subsequence of n<=6 characters, the maximum
        # possible score is 14*n + n*(n-1) + 2 <= 116: at least one gap
        # breaks the longest run. Every literal scores strictly above 120.
        # A bounded probe can prove a full literal page is available before
        # spending Python scoring work on the much larger bloom survivors.
        clause = " WHERE (char_mask & ?) = ?" if mask else ""
        try:
            # The maximum row id is only a cheap plan hint; sparse IDs
            # cannot affect correctness. Tiny fresh corpora use one scan.
            maximum = store.conn.execute("SELECT MAX(id) FROM file_rows").fetchone()[0]
            sample_size = max(1024, min(4096, limit * 16))
            sample_sql = (
                "SELECT COUNT(*), COALESCE(SUM(instr(lower(name), ?) > 0),0), "
                "COALESCE(SUM(instr(lower(name), ?) > 0 OR "
                "length(CAST(name AS BLOB)) <> length(name) OR typeof(name) <> 'text'),0) FROM "
                "(SELECT name, char_mask FROM file_rows {} LIMIT ?)" + clause
            )
            candidates, literal_count, selected_count = (0, 0, 0)
            if maximum is not None and maximum >= 32768:
                candidates, literal_count, selected_count = store.conn.execute(
                    sample_sql.format(""), (needle, needle, sample_size, *params),
                ).fetchone()
            if needle.isdigit() and literal_count >= limit and selected_count * 5 > candidates * 4:
                # A nearly universal literal (e.g. "txt") would just repeat
                # the ordinary scan with extra SQL work. Check the other end
                # of the index before declining: numbered filenames can be
                # much denser at one end than the other.
                tail_candidates, tail_literals, tail_selected = store.conn.execute(
                    sample_sql.format("ORDER BY id DESC"), (needle, needle, sample_size, *params),
                ).fetchone()
                candidates += tail_candidates
                literal_count += tail_literals
                selected_count += tail_selected
            if literal_count >= limit and selected_count * 5 <= candidates * 4:
                # SQLite lower() is ASCII-only: include every non-ASCII or
                # embedded-NUL row that passed the same bloom, then verify
                # with the canonical Python lowercase scorer. No Unicode
                # literal can be lost to the SQL candidate filter.
                literal_sql = sql + (" AND " if mask else " WHERE ") + (
                    "(instr(lower(name), ?) > 0 OR length(CAST(name AS BLOB)) <> length(name) "
                    "OR typeof(name) <> 'text')"
                )
                literal_cursor = store.conn.execute(literal_sql, (*params, needle))
                literal_cursor.row_factory = None
                literals = {}
                for file_id, name in literal_cursor:
                    hay = str(name or "").lower()
                    if needle in hay:
                        score = _score(needle, hay)
                        if score is not None:
                            literals[int(file_id)] = score
                if len(literals) >= limit:
                    if len(literals) > limit * 8:
                        import heapq
                        return heapq.nlargest(limit, literals.items(), key=lambda item: item[1])
                    return sorted(literals.items(), key=lambda item: item[1], reverse=True)[:limit]
        except (sqlite3.Error, ValueError, UnicodeError, TypeError):
            pass  # the canonical scan below retains legacy error behavior
    best: dict[int, float] = {}
    try:
        # Only positional columns are needed; avoid sqlite3.Row wrappers and
        # retaining every candidate row alongside its finished score.
        cursor = store.conn.execute(sql, params)
        cursor.row_factory = None
        for file_id, name in cursor:
            score = _score(needle, str(name or "").lower())
            if score is not None:
                best[int(file_id)] = score
    except Exception:
        return []
    if multi and all(len(token) >= 2 for token in tokens):
        # The full subsequence (including spaces) is not required by the
        # multi-token tier. Look beyond the basename bloom: a token may be
        # present only in a parent folder. SQLite's lower() is ASCII-only, so
        # use Python lower() for non-ASCII queries.
        sql = "SELECT id, name, path FROM files"
        ascii_tokens = [token for token in tokens if token.isascii()]
        compact_dir_query = bool(ascii_tokens) and all(
            "\\" not in token and "\x00" not in token for token in ascii_tokens
        )
        path_params = ascii_tokens
        if compact_dir_query:
            # The files view inserts a backslash between directory and
            # basename. A token without it cannot cross that boundary;
            # evaluate directory membership once per directory.
            clause = (
                "(dir_id IN (SELECT dir_id FROM dirs WHERE instr(lower(path), ?) > 0) "
                "OR instr(lower(name), ?) > 0)"
            )
            sql += " WHERE " + " AND ".join([clause] * len(ascii_tokens))
            path_params = [token for token in ascii_tokens for _ in range(2)]
        elif ascii_tokens:
            sql += " WHERE " + " AND ".join("instr(lower(path), ?) > 0" for _ in ascii_tokens)
        try:
            path_rows = store.conn.execute(sql, path_params)
        except sqlite3.OperationalError as exc:
            # Wrapped/legacy readers can expose the canonical files surface
            # without its compact-directory implementation. Keep the old scan.
            if not compact_dir_query or "no such " not in str(exc):
                raise
            sql = "SELECT id, name, path FROM files WHERE " + " AND ".join(
                "instr(lower(path), ?) > 0" for _ in ascii_tokens
            )
            path_rows = store.conn.execute(sql, ascii_tokens)
        for row in path_rows:
            file_id = int(row[0])
            name, path = str(row[1] or "").lower(), str(row[2] or "").lower()
            name_count = path_count = 0
            for token in tokens:
                in_name = token in name
                in_path = token in path
                if not (in_name or in_path):
                    break
                name_count += in_name
                path_count += in_path
            else:
                score = 200.0 if name_count == len(tokens) else 170.0
                score += 6.0 * name_count
                score += 2.0 * path_count
                best[file_id] = max(score, best.get(file_id, 0.0))
    if len(best) > limit * 8:
        import heapq

        # nlargest keeps input order for equal keys, like the stable full sort.
        return heapq.nlargest(limit, best.items(), key=lambda item: item[1])
    return sorted(best.items(), key=lambda item: item[1], reverse=True)[:limit]


def _paths_for(store, ids: list[int]) -> dict[int, str]:
    """Lowercased paths for the ids that survived scoring.

    Chunked because SQLite's variable limit is 999 by default and a broad
    query can leave thousands of candidates.
    """
    found: dict[int, str] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        placeholders = ",".join("?" * len(chunk))
        try:
            rows = store.conn.execute(
                "SELECT r.id AS id, d.path || '\\' || r.name AS path "
                "FROM file_rows r JOIN dirs d ON d.dir_id = r.dir_id "
                f"WHERE r.id IN ({placeholders})",
                chunk,
            ).fetchall()
        except Exception:
            continue
        for row in rows:
            found[int(row[0])] = str(row[1] or "").lower()
    return found


def _fingerprint(store) -> tuple[int, int, float, float, int]:
    """Content stamp of the files table. File mtimes are not usable here: even
    a read-only WAL open can touch the -wal file's clock, which would make the
    sidecar look stale after every process start. Row facts cannot lie."""
    row = store.conn.execute(
        "SELECT COUNT(*), COALESCE(MAX(id), 0), COALESCE(MAX(mtime), 0.0), "
        "COALESCE(MAX(indexed_at), 0.0) FROM files"
    ).fetchone()
    from .store_metadata import get_meta_if_available
    revision = int(get_meta_if_available(store.conn, "name_path_revision") or 0)
    return (int(row[0]), int(row[1]), float(row[2]), float(row[3]), revision)


def _can_persist_sidecar(store) -> bool:
    """The persisted seal flag matters even before a vault key is installed."""
    from . import vault as _vault_mod

    if _vault_mod.current() is not None:
        return False
    try:
        row = store.conn.execute("SELECT value FROM meta WHERE key = 'sealed'").fetchone()
        return row is None or row[0] == "0"
    except sqlite3.Error:
        return False  # unable to prove plaintext is safe


def _verified_name_fingerprint(store) -> tuple[int, int, float, float, int] | None:
    if not _can_persist_sidecar(store):
        return None
    try:
        before = _fingerprint(store)
        # _fingerprint tolerates legacy/missing meta reads. For reuse, verify
        # the revision explicitly without swallowing a failed read.
        row = store.conn.execute("SELECT value FROM meta WHERE key = 'name_path_revision'").fetchone()
        if before[-1] != int(row[0] if row is not None else 0):
            return None
    except (sqlite3.Error, ValueError, TypeError):
        return None
    return before if _can_persist_sidecar(store) else None


def _discard_sidecars(store) -> None:
    base = Path(str(store.path) + NameIndex.SIDE_SUFFIX)
    for path in [base, *base.parent.glob(base.name + ".*.bin")]:
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass


def _build(store) -> NameIndex:
    from .store import _BM25_LOCK  # also held by local seal/unseal publication

    clock = store.generation_token("names") if hasattr(store, "generation_token") else None
    tracked = store_generation.enabled() and hasattr(store, "conn") and store_generation.tracking_present(store.conn)
    fingerprint = store_generation.fingerprint_words(clock) if clock is not None else _fingerprint(store)

    def current_clock() -> bool:
        return (store.generation_token("names") == clock if clock is not None else not tracked)

    with _BM25_LOCK:
        if _can_persist_sidecar(store) and current_clock():
            index = _load_sidecar(store, fingerprint)
            if index is not None:
                if _can_persist_sidecar(store) and current_clock():
                    return index
                del index
        if not _can_persist_sidecar(store):
            _discard_sidecars(store)
    started = time.perf_counter()
    query = "SELECT id, path, name, char_mask, kind, size, mtime FROM files"
    # The legacy fingerprint already includes the exact row count. The
    # optional generation clock is not a row count; its profile retains the
    # explicit stream choice rather than adding a second query here.
    if streaming_name_build_enabled(fingerprint[0] if clock is None else None):
        cursor = None
        try:
            cursor = store.conn.cursor()
            cursor.row_factory = None
            cursor.execute(query)
        except Exception:
            if cursor is not None:
                cursor.close()
            cursor = None
        try:
            index = NameIndex.from_row_iter(cursor if cursor is not None else (), positional=True)
        except sqlite3.Error:
            # Like fetchall(), a failed SQLite iteration must not publish
            # a partially built index.
            index = NameIndex.from_rows([])
        finally:
            if cursor is not None:
                cursor.close()
        index.build_seconds = time.perf_counter() - started
    else:
        try:
            rows = store.conn.execute(query).fetchall()
        except Exception:
            rows = []
        index = NameIndex.from_rows(rows, time.perf_counter() - started)
        del rows  # The packed index has no references to source SQLite rows.
    with _BM25_LOCK:
        if _can_persist_sidecar(store) and current_clock():
            try:
                index.save_sidecar(Path(str(store.path) + NameIndex.SIDE_SUFFIX), fingerprint)
                # Publish the file-backed representation rather than retaining
                # the equivalent heap allocations until the next process start.
                if len(index.ids) >= MMAP_MIN_FILES and _can_persist_sidecar(store) and current_clock():
                    mapped = _load_sidecar(store, fingerprint)
                    if mapped is not None:
                        if _can_persist_sidecar(store) and current_clock():
                            return mapped
                        del mapped  # release the new mapping before purge (Windows)
            except Exception:
                pass  # the sidecar is a cache, never a requirement
        # Recheck after publication in case an external process sealed during
        # the file write. A subsequent seal also evicts these sidecars itself.
        if not _can_persist_sidecar(store):
            _discard_sidecars(store)
    return index


def _load_sidecar(store, fingerprint: tuple[int, ...] | tuple[int, int, float, float, int]) -> NameIndex | None:
    """Restore the persisted index when the files table has not moved. ~456 ms
    of row decoding becomes one ~40 MB sequential read, and the four text
    blobs are mmapped from the companion file instead of becoming ~25 MB of
    private RAM."""
    path = Path(str(store.path) + NameIndex.SIDE_SUFFIX)
    try:
        if not path.exists():
            return None
        with np.load(path, allow_pickle=False) as data:
            saved = tuple(data["stamps"].tolist())
            if len(saved) != len(fingerprint):
                return None  # a legacy stamp cannot certify a durable generation
            if "alpha_version" not in data.files or \
                    int(data["alpha_version"][0]) != ALPHA_VERSION:
                return None  # tables from a different byte range: rebuild
            if saved != fingerprint:
                return None
            blobs = None
            arrays = {}
            if "bin_sizes" in data.files:
                sizes = data["bin_sizes"].tolist()
                suffix = NameIndex._bin_suffix(saved)
                bin_path = Path(str(path) + "." + suffix + ".bin")
                # The companion carries the four text blobs AND, in the newer
                # layout, every numeric array raw — the expected size grows
                # with the payload, so gate on both, not on the blobs alone.
                expected = sum(sizes)
                numeric_sizes = None
                numeric_order = None
                if "numeric_sizes" in data.files and "numeric_order" in data.files:
                    numeric_sizes = data["numeric_sizes"].tolist()
                    numeric_order = [str(n) for n in data["numeric_order"].tolist()]
                    expected += sum(numeric_sizes)
                if bin_path.exists() and bin_path.stat().st_size == expected:
                    if fingerprint[0] >= MMAP_MIN_FILES:
                        view = np.memmap(bin_path, dtype=np.uint8, mode="r")
                    else:
                        view = np.fromfile(bin_path, dtype=np.uint8)
                        view.flags.writeable = False
                    edges = np.concatenate(([0], np.cumsum(sizes)))
                    blobs = tuple(view[edges[i]:edges[i + 1]] for i in range(4))
                    if numeric_sizes is not None:
                        dtypes = {"ids": np.int64, "masks": np.int64, "sizes": np.int64,
                                  "mtimes": np.float64, "name_len": np.int32,
                                  "name_chars": np.int32, "offsets": np.int64,
                                  "name_offsets": np.int64, "path_offsets": np.int64,
                                  "path_lower_offsets": np.int64, "kind_codes": np.uint8,
                                  "alpha_starts": np.int64, "alpha_positions": np.int32}
                        offset = int(sum(sizes))
                        for name, size in zip(numeric_order, numeric_sizes):
                            arrays[name] = np.frombuffer(
                                view[offset:offset + size], dtype=dtypes[name]
                            )
                            offset += size
            for name in ("ids", "masks", "sizes", "mtimes", "name_len", "name_chars",
                         "offsets", "name_offsets", "path_offsets", "path_lower_offsets",
                         "kind_codes", "alpha_starts", "alpha_positions",
                         "kind_vocab", "blob", "name_blob", "path_blob", "path_lower_blob"):
                if name not in arrays and name in data.files:
                    arrays[name] = data[name]
            index = NameIndex.from_arrays(
                arrays, build_seconds=float(data["build_seconds"][0]), blobs=blobs
            )
        if len(index.ids) == 0 and _row_count(store) > 0:
            return None
        return index
    except Exception:
        try:
            path.unlink()  # a torn or stale sidecar must not linger
            for orphan in path.parent.glob(path.name + ".*.bin"):
                orphan.unlink()
        except OSError:
            pass
        return None


def _row_count(store) -> int:
    try:
        return int(store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
    except Exception:
        return 0


def invalidate() -> None:
    NAME_CACHE.clear()
