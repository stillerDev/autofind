"""In-RAM BM25 over the chunk table — the role tantivy plays for Kensaku.

FTS5 answers a non-selective OR query by scoring every matching row inside
SQLite; on a corpus where most chunks share their vocabulary that costs
~100 ms per query. This module keeps an inverted index as flat numpy arrays
(CSR-style: one postings array plus per-term offsets), so the same query is a
few numpy gathers and a matvec — single-digit milliseconds at 100k chunks
while the whole index costs ~25 MB, not the ~300 MB a dict of per-term arrays
would spend on Python object overhead.

Built lazily in a background thread on the first lexical query; until it is
ready the caller falls back to the FTS5 path, so neither the cold CLI nor the
first server request pay the build. Tokenization here is its own consistent
scheme (case-folded `\\w` runs minus underscore, no diacritic folding), never
mixed with FTS5's index — a query tokenized here only ever matches postings
tokenized here.
"""

from __future__ import annotations

import io
import math
import mmap
import os
import re
import struct
import threading
import time
from array import array
from collections import OrderedDict
from collections.abc import Iterable
from typing import Any, cast

try:
    import zstandard as _zstd
except ImportError:  # optional: uncompressed AFS2 stays valid
    _zstd = cast(Any, None)

from .cjk import cjk_bigrams
from .lazynp import np

# unicode61 splits on everything that is not alphanumeric; \w adds underscore,
# so subtract it. Both sides of the index use this one regex.
TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
# A whole `\w` run, underscores included: `shift_carry`, `os_path_join`.
# Used only to recover the compound form the split above throws away.
RUN_RE = re.compile(r"\w+", re.UNICODE)
K1 = 1.2
B = 0.75
MAX_PREFIX_TERMS = 200  # safety cap on a prefix expansion
SCORE_TILE = 32768
SCORE_TILE_MIN = 250000
_SPARSE_SINGLE_MIN_ROWS = 65536
SCORE_TILE_DEFAULT_MIN = 500_000
DENSE_RANK_MIN = 131_072

# Bumped whenever the tokenizer or the CSR layout changes: the fingerprint
# includes it, so an old sidecar rebuilds instead of serving postings that
# the current query tokenizer can never hit.
BM25_LAYOUT = 2

# Segmented sealed sidecar (AFS2): see SealedSegmentBM25. One decrypt per
# ~SEG_POSTINGS instead of one decrypt of the whole index.
SEG_MAGIC = b"AFS2SEGS"
SEG_POSTINGS = 1_000_000
# Decrypted segments live in one bounded LRU; the cap keeps a pathological
# query (a two-letter prefix over 200 vocabulary terms) from pulling the
# whole index into private RAM.
SEG_CACHE_BYTES = 16 * 1024 * 1024


def tokenize(text: str) -> list[str]:
    """Terms for the index and for the query — the same function on both sides.

    A compound identifier is emitted twice: split into its words, and whole.
    `shift_carry` becomes `shift`, `carry` *and* `shift_carry`. Without the
    whole form the query "shift_carry" is just two common words, and a file
    that says "shift" four hundred times outranks the one file that defines
    it — which is exactly the question an agent asks. The compound is rare,
    so its IDF is high and it wins on its own.
    """
    tokens = [t.lower() for t in TOKEN_RE.findall(text)]
    if "_" not in text:
        return tokens
    for match in RUN_RE.finditer(text):
        run = match.group(0)
        if "_" in run:
            tokens.append(run.lower())
    return tokens


def _narrow(arr: np.ndarray) -> np.ndarray:
    """int64 -> int32 when every value fits: halves the CSR's private RAM.

    313k chunk ids, ~900k vocab offsets and ~900k indptr entries spend
    ~11 MB as int64 on this index; int32 is enough for any realistic
    corpus (a 2-billion-row SQLite index would outgrow RAM anyway) and
    every consumer here only slices or compares values."""
    if arr is None or arr.dtype != np.int64:
        return arr
    if arr.size == 0:
        return arr.astype(np.int32)
    if int(arr.max()) < 2**31 - 1 and int(arr.min()) > -(2**31):
        return arr.astype(np.int32)
    return arr


class InRamBM25:
    """CSR-style postings over every chunk. Immutable once built; the store
    keeps one instance and rebuilds it when the chunk table changes."""

    __slots__ = ("avgdl", "built_in", "doc_len", "fingerprint", "flat_pos", "flat_tfs", "ids", "indptr", "vocab_blob", "vocab_offsets")

    def __init__(self, ids: np.ndarray, doc_len: np.ndarray, avgdl: float,
                 vocab_blob: bytes | memoryview, vocab_offsets: np.ndarray, indptr: np.ndarray,
                 flat_pos: np.ndarray, flat_tfs: np.ndarray,
                 built_in: float) -> None:
        self.ids = ids          # chunk id per row
        self.doc_len = doc_len  # tokens per chunk, same row order
        self.avgdl = avgdl
        self.vocab_blob = vocab_blob  # sorted terms, UTF-8, back to back
        self.vocab_offsets = vocab_offsets  # term i -> blob[vocab_offsets[i]:+1]
        self.indptr = indptr    # offsets: term i -> flat_pos[indptr[i]:indptr[i+1]]
        self.flat_pos = flat_pos  # int32 row positions, grouped by term
        self.flat_tfs = flat_tfs  # float32 term frequencies, same order
        self.built_in = built_in
        self.fingerprint: tuple[int, ...] | None = None  # (chunks count, max id) in sealed sidecars

    @classmethod
    def build(cls, rows: Iterable[tuple[int, str]]) -> InRamBM25:
        if os.environ.get("AUTOFIND_COMPACT_BM25_BUILD", "0") == "1":
            return cls._build_compact(rows)
        started = time.perf_counter()
        # `rows` may be a generator over the chunk table: consuming it lazily
        # keeps one document's text alive at a time instead of all 322 MB of
        # them, which is ~470 MB of peak RSS on the 298k-chunk index.
        ids, lengths = array("q"), array("f")
        # One posting is (position, tf). Typed buffers avoid a Python object
        # per posting; retain the established per-term accumulation but copy
        # each term directly into the final CSR when the vocabulary is sorted.
        pos_by_term: dict[str, array] = {}
        tf_by_term: dict[str, array] = {}
        total = 0
        for position, (chunk_id, text) in enumerate(rows):
            ids.append(chunk_id)
            # Same bigram transform and tokenization as the original builder.
            tokens = tokenize(cjk_bigrams(text))
            lengths.append(len(tokens))
            counts: dict[str, int] = {}
            for token in tokens:
                counts[token] = counts.get(token, 0) + 1
            total += len(counts)
            for term, tf in counts.items():
                positions = pos_by_term.get(term)
                if positions is None:
                    positions = pos_by_term[term] = array("i")
                    tf_by_term[term] = array("H")
                positions.append(position)
                tf_by_term[term].append(tf)
        id_array = np.frombuffer(ids, dtype=np.int64)
        doc_len = np.frombuffer(lengths, dtype=np.float32)
        avgdl = float(doc_len.mean()) if len(doc_len) else 1.0
        # Preserve the exact sorted UTF-8 vocabulary and native CSR widths.
        # Preallocate and populate one term at a time instead of retaining a
        # NumPy view for every term followed by a full concatenate copy. Drop
        # consumed posting arrays so they do not coexist with the final CSR.
        sorted_terms = sorted(pos_by_term)
        vocab = bytearray()
        vocab_offsets = np.zeros(len(sorted_terms) + 1, dtype=np.int64)
        indptr = np.zeros(len(sorted_terms) + 1, dtype=np.int64)
        flat_pos = np.empty(total, dtype=np.int32)
        flat_tfs = np.empty(total, dtype=np.uint16)
        at = 0
        for index, term in enumerate(sorted_terms):
            vocab.extend(term.encode("utf-8"))
            vocab_offsets[index + 1] = len(vocab)
            positions = pos_by_term.pop(term)
            tfs = tf_by_term.pop(term)
            end = at + len(positions)
            flat_pos[at:end] = np.frombuffer(positions, dtype=np.int32)
            flat_tfs[at:end] = np.frombuffer(tfs, dtype=np.uint16)
            at = end
            indptr[index + 1] = at
            del positions, tfs
        vocab_blob = bytes(vocab)
        return cls(_narrow(id_array), doc_len, avgdl, vocab_blob, _narrow(vocab_offsets), _narrow(indptr), flat_pos, flat_tfs,
                   time.perf_counter() - started)

    @classmethod
    def _build_compact(cls, rows: Iterable[tuple[int, str]]) -> InRamBM25:
        """Same CSR, smaller transient term/posting representation.

        Singletons (common for identifiers, hashes and source code) store one
        packed integer rather than two Python array objects and map entries.
        Upgrade to typed posting buffers only when a second chunk contains the
        term. Flatten directly into final arrays, without a list of views per
        term plus concatenate copies. No plaintext temporary file or layout
        change; works with the existing sealed and mmap writers.
        """
        started = time.perf_counter()
        ids, lengths = array("q"), array("f")
        postings: dict[str, int | tuple[array, array]] = {}
        total = 0
        for position, (chunk_id, text) in enumerate(rows):
            ids.append(chunk_id)
            tokens = tokenize(cjk_bigrams(text))
            lengths.append(len(tokens))
            counts: dict[str, int] = {}
            for token in tokens:
                counts[token] = counts.get(token, 0) + 1
            total += len(counts)
            for term, tf in counts.items():
                # Keep the legacy uint16/int32 bounds even for singleton terms.
                if tf > 65535 or position > 2**31 - 1:
                    raise OverflowError("BM25 posting exceeds storage width")
                previous = postings.get(term)
                if previous is None:
                    postings[term] = (position << 16) | tf
                elif isinstance(previous, int):
                    postings[term] = (
                        array("i", [previous >> 16, position]),
                        array("H", [previous & 65535, tf]),
                    )
                else:
                    previous[0].append(position)
                    previous[1].append(tf)

        id_array = np.frombuffer(ids, dtype=np.int64)
        doc_len = np.frombuffer(lengths, dtype=np.float32)
        avgdl = float(doc_len.mean()) if len(doc_len) else 1.0
        sorted_terms = sorted(postings)
        vocab_offsets = np.zeros(len(sorted_terms) + 1, dtype=np.int64)
        indptr = np.zeros(len(sorted_terms) + 1, dtype=np.int64)
        flat_pos = np.empty(total, dtype=np.int32)
        flat_tfs = np.empty(total, dtype=np.uint16)
        vocab = bytearray()
        at = 0
        for index, term in enumerate(sorted_terms):
            vocab.extend(term.encode("utf-8"))
            vocab_offsets[index + 1] = len(vocab)
            entry = postings.pop(term)
            if isinstance(entry, int):
                flat_pos[at] = entry >> 16
                flat_tfs[at] = entry & 65535
                at += 1
            else:
                positions, tfs = entry
                size = len(positions)
                flat_pos[at:at + size] = np.frombuffer(positions, dtype=np.int32)
                flat_tfs[at:at + size] = np.frombuffer(tfs, dtype=np.uint16)
                at += size
            indptr[index + 1] = at
        return cls(_narrow(id_array), doc_len, avgdl, bytes(vocab), _narrow(vocab_offsets),
                   _narrow(indptr), flat_pos, flat_tfs, time.perf_counter() - started)

    def to_arrays(self) -> dict:
        """npz-ready dict of the CSR - the sealed sidecar stores exactly this."""
        return {
            "ids": self.ids, "doc_len": self.doc_len,
            "avgdl": np.asarray([self.avgdl], dtype=np.float64),
            "vocab_blob": np.frombuffer(self.vocab_blob, dtype=np.uint8),
            "vocab_offsets": self.vocab_offsets, "indptr": self.indptr,
            "flat_pos": self.flat_pos, "flat_tfs": self.flat_tfs,
        }

    def write_memmap_sidecar(self, prefix) -> None:
        """Persist the two big arrays as .npy files so the next process can
        mmap them instead of holding ~15 MB of private RAM. The fingerprint
        is part of the file name: a rebuild writes new files rather than
        touching ones another process may be reading (Windows)."""
        import numpy as np
        prefix = str(prefix)
        np.save(prefix + ".pos.npy", np.ascontiguousarray(self.flat_pos))
        np.save(prefix + ".tfs.npy", np.ascontiguousarray(self.flat_tfs))

    def attach_memmap(self, prefix) -> None:
        """Swap the two big in-RAM arrays for file-backed views. The pages
        fault in on demand and live in the OS file cache - they count toward
        RSS but never toward private (USS) memory."""
        import numpy as np
        prefix = str(prefix)
        self.flat_pos = np.load(prefix + ".pos.npy", mmap_mode="r")
        self.flat_tfs = np.load(prefix + ".tfs.npy", mmap_mode="r")

    @classmethod
    def from_arrays(cls, arrays: dict) -> InRamBM25:
        index = cls.__new__(cls)
        index.ids = _narrow(arrays["ids"])
        index.doc_len = arrays["doc_len"]
        avg = arrays.get("avgdl")
        index.avgdl = float(avg[0]) if avg is not None and avg.size else 1.0
        index.vocab_blob = bytes(arrays["vocab_blob"])
        index.vocab_offsets = _narrow(arrays["vocab_offsets"])
        index.indptr = _narrow(arrays["indptr"])
        index.flat_pos = arrays["flat_pos"]
        index.flat_tfs = arrays["flat_tfs"]
        index.built_in = 0.0
        fp = arrays.get("fingerprint")
        index.fingerprint = tuple(int(v) for v in fp) if fp is not None else None
        return index

    def _term(self, index: int) -> str:
        lo, hi = self.vocab_offsets[index], self.vocab_offsets[index + 1]
        return bytes(self.vocab_blob[lo:hi]).decode("utf-8")

    def _exact_positions(self, token: str) -> np.ndarray | None:
        """Chunk positions of the exact term, or None when it is not indexed."""
        n_terms = len(self.vocab_offsets) - 1
        lo, hi = 0, n_terms
        while lo < hi:
            mid = (lo + hi) // 2
            if self._term(mid) < token:
                lo = mid + 1
            else:
                hi = mid
        if lo >= n_terms or self._term(lo) != token:
            return None
        return self._postings(lo)[0]

    def _postings(self, index: int) -> tuple[np.ndarray, np.ndarray]:
        lo, hi = self.indptr[index], self.indptr[index + 1]
        return self.flat_pos[lo:hi], self.flat_tfs[lo:hi]

    def search(self, text: str, limit: int, *, allowed_chunks: list[int] | None = None,
               allow_native: bool = False, allow_native_scope: bool = False) -> list[tuple[int, float]]:
        """Rank chunks for free text; returns (chunk_id, score) best first.

        Every query token matches its exact term plus every vocabulary term
        that starts with it — the same prefix policy the FTS5 query builder
        applies (`"term"*`), implemented as a sorted-vocab range scan."""
        tokens = tokenize(cjk_bigrams(text))
        if not tokens or not len(self.vocab_offsets) > 1:
            return []
        count = len(self.ids)
        if len(tokens) == 1 and count >= _SPARSE_SINGLE_MIN_ROWS and limit > 0 and type(self) is InRamBM25:
            sparse = self._single_sparse_term(tokens[0], limit, allowed_chunks)
            if sparse is not None:
                return sparse
        if allow_native_scope and allowed_chunks is not None and type(self) is InRamBM25:
            from .bm25_scoped import search as scoped_search

            scoped_result = scoped_search(self, tokens, limit, allowed_chunks)
            if scoped_result is not None:
                return scoped_result
        scores = np.zeros(count, dtype=np.float32)
        # One token, one score. Prefix expansion matches `shift`, `shifting`,
        # `shifted` and `shiftless` for the query "shift"; summing them made a
        # document that merely owns more variants outrank the document that
        # repeats the word, and on the real index it put `encodings/aliases.py`
        # (full of `shift_jis` names) above the file defining `shift_carry`.
        # Taking the best expansion per token is what "this token matched"
        # should mean; several tokens still add up.
        token_best = scores if len(tokens) == 1 else np.zeros(count, dtype=np.float32)
        matched_any = False
        n_terms = len(self.vocab_offsets) - 1
        for token in tokens:
            # Binary search over the UTF-8 blob: byte order is codepoint order,
            # so this ranks terms exactly like sorted() did.
            lo, hi = 0, n_terms
            while lo < hi:
                mid = (lo + hi) // 2
                term = self._term(mid)
                if term < token:
                    lo = mid + 1
                else:
                    hi = mid
            token_best.fill(0.0)
            matched = 0
            index = lo
            # Only the first MAX_PREFIX_TERMS terms ever contribute to scoring.
            while index < n_terms and matched < MAX_PREFIX_TERMS:
                term = self._term(index)
                if not term.startswith(token):
                    break
                matched += 1
                index += 1
            if matched:
                if not self._score_prefix_batch(lo, index, token_best):
                    for term_index in range(lo, index):
                        self._score_index(term_index, token_best, allow_native=allow_native)
                matched_any = True
            if matched == 0 and lo > 0 and self._term(lo - 1) == token:
                # an exact term can sit just before the insertion point when
                # the prefix scan started past it
                self._score_index(lo - 1, token_best, allow_native=allow_native)
                matched_any = True
            if token_best is not scores:
                scores += token_best
        if not matched_any:
            return []
        # No later ranking phase uses this private token accumulation buffer.
        del token_best
        # A compound the caller typed is a requirement, not a hint. Typing
        # `zoom_camera_1_to_1` asks for that identifier; without this the page
        # filled with files that merely say "zoom" and "camera" (a rig widget
        # with a zoom control, a JSON header) and the two files that contain
        # the identifier sat at ranks 2 and 6. Only compounds that exist in the
        # vocabulary filter anything, so a misspelt identifier still returns
        # the fuzzy and vector answers instead of nothing.
        keep = None
        for token in tokens:
            if "_" not in token:
                continue
            positions = self._exact_positions(token)
            if positions is None:
                continue
            mask = np.zeros(count, dtype=bool)
            mask[positions] = True
            keep = mask if keep is None else (keep & mask)
        if keep is not None and keep.any():
            scores[~keep] = 0.0
        if allowed_chunks is not None:
            # Score the same global statistics and terms, mask before top-k.
            # On the bounded scope, sort ties by chunk id for reproducibility.
            hits = np.flatnonzero(scores * np.isin(self.ids, allowed_chunks))
            if not len(hits) or limit <= 0:
                return []
            top = hits[np.lexsort((self.ids[hits], -scores[hits]))[:limit]]
            return [(int(self.ids[i]), float(scores[i])) for i in top]
        return self._rank_unscoped_scores(scores, limit)

    def _rank_unscoped_scores(self, scores: np.ndarray, limit: int) -> list[tuple[int, float]]:
        # When every chunk matched, flatnonzero is just an identity index: it
        # and a gathered score copy duplicate corpus-sized arrays for no gain.
        # Keep the exact same partition/sort keys (including ties), reusing
        # the request's private scores as negative sort keys.
        # Quickly rule out ordinary sparse queries without another complete
        # score scan. The sample can only reject, never prove dense matching.
        if (len(scores) >= DENSE_RANK_MIN and scores[::max(1, len(scores) // 64)].all()
                and np.count_nonzero(scores) == len(scores)):
            take = min(limit, len(scores))
            np.negative(scores, out=scores)
            top = np.argpartition(scores, take - 1)[:take]
            top = top[np.argsort(scores[top])]
            return [(int(self.ids[i]), float(-scores[i])) for i in top]
        hits = np.flatnonzero(scores)
        if not len(hits):
            return []
        take = min(limit, len(hits))
        top = hits[np.argpartition(-scores[hits], take - 1)[:take]]
        top = top[np.argsort(-scores[top])]
        return [(int(self.ids[i]), float(scores[i])) for i in top]

    def _score_prefix_batch(self, lo: int, hi: int, scores: np.ndarray) -> bool:
        """Merge many small contiguous postings in one exact bounded NumPy pass."""
        if (type(self) is not InRamBM25 or hi - lo < 8
                or os.environ.get("AUTOFIND_BOUNDED_BM25_SCORE", "0") == "1"):
            return False
        start, stop = int(self.indptr[lo]), int(self.indptr[hi])
        if start < 0 or stop > len(self.flat_pos) or stop - start > 32768 or stop <= start:
            return False
        dfs = np.diff(self.indptr[lo:hi + 1])
        count = len(self.ids)
        if np.any(dfs < 0) or np.any(dfs > count):
            return False
        positions = self.flat_pos[start:stop]
        tfs = self.flat_tfs[start:stop]
        if len(positions) != stop - start or len(tfs) != len(positions):
            return False
        if np.any(positions < 0) or np.any(positions >= count):
            return False
        # The scalar scorer relies on unique positions within each term.
        # Across terms, repeated positions intentionally take the maximum.
        disorder = positions[1:] <= positions[:-1]
        if disorder.any():
            boundaries = self.indptr[lo + 1:hi] - start - 1
            boundaries = boundaries[(boundaries >= 0) & (boundaries < len(disorder))]
            disorder[boundaries] = False
            if disorder.any():
                return False
        idfs = np.asarray([
            math.log((count - int(df) + 0.5) / (int(df) + 0.5) + 1.0) for df in dfs
        ], dtype=np.float64)
        idf = np.repeat(idfs, dfs)
        dl = self.doc_len[positions]
        contribution = idf * (tfs * (K1 + 1.0)) / (
            tfs + K1 * (1.0 - B + B * dl / self.avgdl)
        )
        contribution = contribution.astype(np.float32)
        if not np.isfinite(contribution).all():
            return False
        np.maximum.at(scores, positions, contribution)
        return True

    def _single_sparse_term(self, token: str, limit: int,
                            allowed_chunks: list[int] | None) -> list[tuple[int, float]] | None:
        """Exact sparse rank for one vocabulary posting list; None means dense fallback."""
        if "_" in token:
            return None
        n_terms = len(self.vocab_offsets) - 1
        lo, hi = 0, n_terms
        while lo < hi:
            mid = (lo + hi) // 2
            if self._term(mid) < token:
                lo = mid + 1
            else:
                hi = mid
        if lo >= n_terms or not self._term(lo).startswith(token):
            if lo > 0 and self._term(lo - 1) == token:
                return None  # preserve legacy insertion-point exact fallback
            return []
        if lo + 1 < n_terms and self._term(lo + 1).startswith(token):
            return None
        count = len(self.ids)
        df = int(self.indptr[lo + 1] - self.indptr[lo])
        # Broad postings keep the established dense and optional bounded
        # scorer. Sparse rows need no count-sized score or token-best arrays.
        if df > min(count // 4, 16384):
            return None
        positions, tfs = self._postings(lo)
        if not df:
            return []
        if (len(positions) != df or positions[0] < 0 or positions[-1] >= count
                or np.any(positions[1:] <= positions[:-1])):
            return None
        idf = math.log((count - df + 0.5) / (df + 0.5) + 1.0)
        dl = self.doc_len[positions]
        contribution = idf * (tfs * (K1 + 1.0)) / (
            tfs + K1 * (1.0 - B + B * dl / self.avgdl)
        )
        scores = np.maximum(0.0, contribution.astype(np.float32))
        # Damaged non-finite rows must follow the legacy dense rules.
        if not np.isfinite(scores).all():
            return None
        hit_mask = scores != 0.0
        if allowed_chunks is not None:
            hit_mask &= np.isin(self.ids[positions], allowed_chunks)
        hits = np.flatnonzero(hit_mask)
        if not len(hits):
            return []
        if allowed_chunks is not None:
            top = hits[np.lexsort((self.ids[positions[hits]], -scores[hits]))[:limit]]
        else:
            take = min(limit, len(hits))
            top = hits[np.argpartition(-scores[hits], take - 1)[:take]]
            top = top[np.argsort(-scores[top])]
        return [(int(self.ids[positions[i]]), float(scores[i])) for i in top]

    def _score_index(self, index: int, scores: np.ndarray, *, allow_native: bool = False) -> None:
        """Merge this term's BM25 contribution into `scores`, keeping the best.

        `positions` are unique inside one term, so the read-modify-write on a
        fancy-indexed copy is exact.
        """
        positions, tfs = self._postings(index)
        df = len(positions)
        if not df:
            return
        idf = math.log((len(self.ids) - df + 0.5) / (df + 0.5) + 1.0)
        # Borrow the same immutable postings and query-private score array.
        # Never change token aggregation or the NumPy top-k tie policy.
        if allow_native and type(self) is InRamBM25 and K1 == 1.2 and B == 0.75:
            from .native_bm25 import MIN_POSTINGS, score_postings

            if df >= MIN_POSTINGS and score_postings(positions, tfs, self.doc_len, scores, self.avgdl, idf):
                return
        # Very broad ordinary postings benefit from cache-sized arithmetic
        # even without the low-memory profile. The lower opt-in threshold and
        # segmented encrypted-reader policy retain their existing behavior.
        if ((type(self) is InRamBM25 and df >= SCORE_TILE_DEFAULT_MIN)
                or (df >= SCORE_TILE_MIN
                    and os.environ.get("AUTOFIND_BOUNDED_BM25_SCORE", "0") == "1")):
            # The global IDF and average document length are unchanged. Each
            # posting is unique within a term, so independent slices preserve
            # every element's arithmetic and the final top-k tie policy.
            for lo in range(0, df, SCORE_TILE):
                hi = min(lo + SCORE_TILE, df)
                self._score_postings(positions[lo:hi], tfs[lo:hi], idf, scores)
        else:
            self._score_postings(positions, tfs, idf, scores)

    def _score_postings(self, positions: np.ndarray, tfs: np.ndarray,
                        idf: float, scores: np.ndarray) -> None:
        dl = self.doc_len[positions]
        contribution = idf * (tfs * (K1 + 1.0)) / (
            tfs + K1 * (1.0 - B + B * dl / self.avgdl)
        )
        current = scores[positions]
        np.maximum(current, contribution.astype(np.float32), out=current)
        scores[positions] = current


# ------------------------------------------------------- segmented sidecar
#
# The monolithic sealed sidecar (one AES-GCM blob over the whole npz) costs a
# cold CLI one full decryption of ~145 MB and a sealed server its whole
# postings in private RAM. AFS2 fixes both: small arrays stay in one sealed
# header blob, the postings are split into SEG_POSTINGS chunks that are each
# sealed separately, and the file is memory-mapped so ciphertext pages never
# count toward private memory. A query decrypts its header once and only the
# segments that actually hold postings for its terms.



def write_sealed_segments(path, index: InRamBM25, vault, seg_postings: int = SEG_POSTINGS,
                          retire=None) -> None:
    """Write `index` as an AFS2 sidecar: sealed JSON/npz header + sealed segments.

    Layout: `SEG_MAGIC | u64 header_len | sealed_header | (u64 len | sealed_seg)*`.
    The segment plaintext is `pos_part (4*n bytes) || tfs_part (2*n bytes)`, so
    a posting range inside a segment is two aligned byte slices.

    The payload lands in a temp file and swaps in with os.replace: a live
    reader keeps the previous sidecar mapped, and Windows refuses to truncate
    or replace a mapped path — the mmap'd AFS2 server used to die here with
    `Errno 22` at the end of every reindex. `retire` is the cached reader to
    close between retries; by the time it is closed the search cache already
    serves the fresh RAM index, so no query reads from a closed mapping.
    """
    total = len(index.flat_pos)
    bounded = (total > seg_postings > 0
               and isinstance(index.flat_pos, np.ndarray) and isinstance(index.flat_tfs, np.ndarray)
               and index.flat_pos.ndim == index.flat_tfs.ndim == 1
               and index.flat_pos.dtype.itemsize == 4 and index.flat_tfs.dtype.itemsize == 2
               and len(index.flat_tfs) == total)
    pos_bytes = b"" if bounded else np.ascontiguousarray(index.flat_pos).tobytes()
    tfs_bytes = b"" if bounded else np.ascontiguousarray(index.flat_tfs).tobytes()
    # Postings are highly repetitive; zstd cuts the sealed sidecar roughly in
    # half before encryption. The header records the choice so old sidecars
    # keep loading unchanged.
    compressor = _zstd.ZstdCompressor(level=3) if _zstd is not None else None
    sealed_segments: list[bytes] = []
    seg_postings_list: list[int] = []
    for lo in range(0, total, seg_postings):
        hi = min(lo + seg_postings, total)
        if bounded:
            # Both arrays are immutable CSR sources. Materialize only the
            # same byte range the current sealed segment consumes.
            blob = (np.ascontiguousarray(index.flat_pos[lo:hi]).tobytes()
                    + np.ascontiguousarray(index.flat_tfs[lo:hi]).tobytes())
        else:
            blob = pos_bytes[lo * 4 : hi * 4] + tfs_bytes[lo * 2 : hi * 2]
        if compressor is not None:
            blob = compressor.compress(blob)
        sealed_segments.append(vault.seal(blob))
        seg_postings_list.append(hi - lo)
    header = {
        "ids": _narrow(np.asarray(index.ids)),
        "doc_len": index.doc_len,
        "avgdl": np.asarray([float(index.avgdl)], dtype=np.float64),
        "vocab_blob": np.frombuffer(index.vocab_blob, dtype=np.uint8),
        "vocab_offsets": _narrow(np.asarray(index.vocab_offsets)),
        "indptr": _narrow(np.asarray(index.indptr)),
        "fingerprint": np.asarray(index.fingerprint or (-1, -1), dtype=np.int64),
        "seg_postings": np.asarray(seg_postings_list, dtype=np.int64),
        "seg_sealed": np.asarray([len(s) for s in sealed_segments], dtype=np.int64),
        "compressed": np.asarray([1 if compressor is not None else 0], dtype=np.int64),
    }
    bio = io.BytesIO()
    cast(Any, np.savez)(bio, **header)
    header_plain = bio.getvalue()
    # The header is ~23 MB of vocab blob + CSR offsets; zstd cuts it roughly
    # in half before sealing, so every process open decrypts and holds less.
    # The loader recognizes the frame by its magic (old sidecars stay valid).
    if _zstd is not None:
        header_plain = _zstd.ZstdCompressor(level=3).compress(header_plain)
    sealed_header = vault.seal(header_plain)
    tmp = path.with_name(f"{path.name}.tmp{os.getpid()}")
    with open(tmp, "wb") as out:
        out.write(SEG_MAGIC)
        out.write(struct.Struct("<Q").pack(len(sealed_header)))
        out.write(sealed_header)
        for sealed in sealed_segments:
            out.write(struct.Struct("<Q").pack(len(sealed)))
            out.write(sealed)
        out.flush()
        os.fsync(out.fileno())
    for _ in range(25):
        try:
            os.replace(tmp, path)
            return
        except OSError:
            # the previous sidecar is still mapped: retire the cached reader
            # (a live BufferError means a slice is in flight; it passes) and
            # give the swap another chance
            if retire is not None:
                try:
                    retire.close()
                except (BufferError, OSError, ValueError):
                    pass
                retire = None
            time.sleep(0.2)
    try:
        os.replace(tmp, path)
    except OSError:
        # the reader never went away; keep the stale sidecar (its fingerprint
        # discards it on the next cold load) and stop littering the directory
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


class _SegLRU:
    """Bounded store of decrypted segment bytes, keyed by segment index."""

    def __init__(self, max_bytes: int = SEG_CACHE_BYTES) -> None:
        self._items: OrderedDict[int, bytes] = OrderedDict()
        self._bytes = 0
        self._max = max_bytes
        self._lock = threading.Lock()

    def get(self, key: int) -> bytes | None:
        with self._lock:
            blob = self._items.get(key)
            if blob is not None:
                self._items.move_to_end(key)
            return blob

    def put(self, key: int, blob: bytes) -> None:
        with self._lock:
            if key in self._items:
                return
            self._items[key] = blob
            self._bytes += len(blob)
            # Evict oldest first until the cache is genuinely bounded. The old
            # `len(self._items) > 1` guard let one oversized last segment stay
            # resident forever, defeating the byte cap. The just-added segment
            # is evicted only if it alone exceeds the cap; the caller still
            # holds `blob`, so the current query stays correct.
            while self._bytes > self._max and self._items:
                _, evicted = self._items.popitem(last=False)
                self._bytes -= len(evicted)


class SealedSegmentBM25(InRamBM25):
    """InRamBM25 whose postings come from an AFS2 sidecar on demand.

    The small arrays are decrypted once at open (~10 MB); `_postings`
    decrypts only the segments a term touches and keeps them in a bounded
    LRU. `search` and `fingerprint` behave exactly like the in-RAM parent, so
    the store can hold either without caring.
    """

    __slots__ = (
        "_compressed",
        "_decompressor",
        "_file",
        "_lru",
        "_map",
        "_seg_postings",
        "_seg_sealed",
        "_segs_start",
        "_vault",
    )

    def __init__(self, header_arrays: dict, map_, file, vault, segs_start: int) -> None:
        self.ids = _narrow(header_arrays["ids"])
        self.doc_len = header_arrays["doc_len"]
        avg = header_arrays.get("avgdl")
        self.avgdl = float(avg[0]) if avg is not None and avg.size else 1.0
        self.vocab_blob = bytes(header_arrays["vocab_blob"])
        self.vocab_offsets = _narrow(header_arrays["vocab_offsets"])
        self.indptr = _narrow(header_arrays["indptr"])
        fp = header_arrays.get("fingerprint")
        self.fingerprint = (
            tuple(int(v) for v in fp)
            if fp is not None and fp.size and int(fp[0]) >= 0
            else None
        )
        self.flat_pos = cast(Any, None)  # postings live on disk; slices materialise below
        self.flat_tfs = cast(Any, None)
        self.built_in = 0.0
        self._map = map_
        self._file = file
        self._vault = vault
        self._seg_postings = [int(n) for n in header_arrays["seg_postings"]]
        self._seg_sealed = [int(n) for n in header_arrays["seg_sealed"]]
        self._segs_start = segs_start
        self._lru = _SegLRU()
        flag = header_arrays.get("compressed")
        self._compressed = bool(flag is not None and flag.size and int(flag[0]))
        self._decompressor = _zstd.ZstdDecompressor() if self._compressed and _zstd else None

    def close(self) -> None:
        mapping, handle = getattr(self, "_map", None), getattr(self, "_file", None)
        self._map = None
        self._file = None
        if mapping is not None:
            try:
                mapping.close()
            except (BufferError, OSError, ValueError):
                pass
        if handle is not None:
            try:
                handle.close()
            except (BufferError, OSError, ValueError):
                pass

    def _segment_bytes(self, seg: int) -> bytes:
        cached = self._lru.get(seg)
        if cached is not None:
            return cached
        prefix = self._segs_start + seg * 8 + sum(self._seg_sealed[:seg])
        sealed_len = self._seg_sealed[seg]
        raw = self._map[prefix : prefix + 8 + sealed_len]
        (length,) = struct.Struct("<Q").unpack(raw[:8])
        blob = self._vault.open_bytes(raw[8 : 8 + length])
        if self._compressed and self._decompressor is not None:
            blob = self._decompressor.decompress(blob)
        self._lru.put(seg, blob)
        return blob

    def _postings(self, index: int) -> tuple[np.ndarray, np.ndarray]:
        lo, hi = int(self.indptr[index]), int(self.indptr[index + 1])
        if hi <= lo:
            return np.empty(0, dtype=np.int32), np.empty(0, dtype=np.uint16)
        # Segment k covers postings [starts[k], starts[k+1]); the query range
        # is sliced out of every segment it touches. One term usually sits in
        # one segment; a 200-term prefix expansion may fan out wider.
        pos_parts, tfs_parts = [], []
        base = 0
        for seg, count in enumerate(self._seg_postings):
            start, end = base, base + count
            base = end
            if end <= lo:
                continue
            if start >= hi:
                break
            blob = self._segment_bytes(seg)
            s_lo, s_hi = max(lo, start) - start, min(hi, end) - start
            pos_parts.append(np.frombuffer(blob[s_lo * 4 : s_hi * 4], dtype=np.int32))
            tfs_parts.append(
                np.frombuffer(blob[count * 4 + s_lo * 2 : count * 4 + s_hi * 2],
                              dtype=np.uint16)
            )
        if len(pos_parts) == 1:
            return pos_parts[0], tfs_parts[0]
        return (
            np.concatenate(pos_parts),
            np.concatenate(tfs_parts),
        )

    @classmethod
    def open(cls, path, vault) -> SealedSegmentBM25 | None:
        """Open an AFS2 sidecar, decrypting only the header. None on any
        mismatch — the caller falls back to the monolithic loader."""
        file = None
        map_ = None
        try:
            file = open(path, "rb")
            map_ = mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ)
            if map_[:8] != SEG_MAGIC:
                map_.close()
                file.close()
                return None
            (hdr_len,) = struct.Struct("<Q").unpack(map_[8:16])
            # memoryview slice: no copy of the ~30 MB ciphertext header
            plain = vault.open_bytes(memoryview(map_)[16 : 16 + hdr_len])
            if _zstd is not None and plain[:4] == b"\x28\xb5\x2f\xfd":
                plain = _zstd.ZstdDecompressor().decompress(plain)
            data = np.load(io.BytesIO(plain), allow_pickle=False)
            header_arrays = {name: data[name] for name in data.files}
            data.close()
            # Both buffers are transient: without the dels the ~32 MB plaintext
            # plus its ciphertext source stay reachable until the constructor
            # returns, and the first-request RSS peak doubles for nothing.
            del plain, data
            return cls(header_arrays, map_, file, vault, 16 + hdr_len)
        except Exception:
            if map_ is not None:
                try:
                    map_.close()
                except Exception:
                    pass
            if file is not None:
                try:
                    file.close()
                except Exception:
                    pass
            return None
