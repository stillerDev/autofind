"""Optional exact narrow-scope scoring over the canonical in-RAM BM25 CSR."""

from __future__ import annotations

import math

from . import native_bm25_scope
from .lazynp import np


def _prefix_range(index, token: str, cap: int) -> range:
    """Same sorted-vocabulary prefix cap and exact fallback as the dense scorer."""
    n_terms = len(index.vocab_offsets) - 1
    lo, hi = 0, n_terms
    while lo < hi:
        mid = (lo + hi) // 2
        if index._term(mid) < token:
            lo = mid + 1
        else:
            hi = mid
    end = lo
    while end < n_terms and end - lo < cap:
        if not index._term(end).startswith(token):
            break
        end += 1
    if end == lo and lo > 0 and index._term(lo - 1) == token:
        return range(lo - 1, lo)
    return range(lo, end)


def search(index, tokens, limit, allowed_chunks):
    """Return exact scoped results, or None to retain the dense query plan."""
    # Import at the call site to avoid a dependency cycle with bm25.py.
    from .bm25 import K1, MAX_PREFIX_TERMS, B

    if (
        limit <= 0
        or not 1 <= len(tokens) <= 64
        or K1 != 1.2
        or B != 0.75
        or index.flat_pos.dtype != np.dtype("int32")
        or index.flat_tfs.dtype != np.dtype("uint16")
        or index.flat_pos.ndim != 1
        or index.flat_tfs.ndim != 1
        or len(index.flat_pos) != len(index.flat_tfs)
        or not index.flat_pos.flags.c_contiguous
        or not index.flat_tfs.flags.c_contiguous
        or len(index.vocab_offsets) != len(index.indptr)
        or any(
            a.ndim != 1
            or a.dtype not in (np.dtype("int32"), np.dtype("int64"))
            or not a.flags.c_contiguous
            for a in (index.indptr, index.vocab_offsets)
        )
    ):
        return None
    scope = native_bm25_scope.select(index, allowed_chunks)
    if scope is None:
        return None
    try:
        # Everything below is sized to the admitted row count, not the corpus;
        # immutable packed index arrays are borrowed by the intersection kernel.
        rows = scope.rows
        lengths = index.doc_len[rows]
        ids = index.ids[rows]
        count = len(index.ids)
        scores = np.zeros(len(rows), dtype=np.float32)
        token_best = scores if len(tokens) == 1 else np.zeros(len(rows), dtype=np.float32)
        matched_any = False
        for token in tokens:
            token_best.fill(0.0)
            for term in _prefix_range(index, token, MAX_PREFIX_TERMS):
                matched_any = True
                start, stop = int(index.indptr[term]), int(index.indptr[term + 1])
                if start < 0 or stop < start or stop > len(index.flat_pos) or stop - start > count:
                    return None
                positions = index.flat_pos[start:stop]
                if not len(positions):
                    continue
                pair = scope.intersect(positions)
                if pair is None:
                    return None
                local, post = pair
                if not len(local):
                    continue
                # IDF/average lengths remain GLOBAL; only gather actual matched
                # scope postings. Preserve NumPy's original FP32/64 arithmetic.
                tf = index.flat_tfs[start:stop][post]
                df = stop - start
                idf = math.log((count - df + 0.5) / (df + 0.5) + 1.0)
                contribution = (
                    idf
                    * (tf * (K1 + 1.0))
                    / (tf + K1 * (1.0 - B + B * lengths[local] / index.avgdl))
                )
                addition = contribution.astype(np.float32)
                if not np.isfinite(addition).all():
                    return None
                current = token_best[local]
                np.maximum(current, addition, out=current)
                token_best[local] = current
            # Repeated query tokens intentionally add again in original order.
            if token_best is not scores:
                scores += token_best
        if not matched_any:
            return []

        # A legacy compound requirement applies ONLY when its intersection
        # across all corpus rows exists. A misspelt or globally incompatible
        # compound pair must not suppress otherwise relevant scoped rows.
        compounds = list(dict.fromkeys(t for t in tokens if "_" in t))
        if len(compounds) > native_bm25_scope.MAX_COMPOUNDS:
            return None
        keep = np.ones(len(rows), dtype=bool)
        validated = []
        for token in compounds:
            positions = index._exact_positions(token)
            if positions is None:
                continue
            pair = scope.intersect(positions)
            if pair is None:
                return None
            local, _ = pair
            present = np.zeros(len(rows), dtype=bool)
            present[local] = True
            keep &= present
            validated.append(positions)
        if validated:
            if keep.any():
                scores[~keep] = 0.0
            else:
                global_match = scope.any_common(validated)
                if global_match is None:
                    return None
                if global_match:
                    return []
        hits = np.flatnonzero(scores)
        if not len(hits):
            return []
        # Identical scoped tie policy, with both candidates and their scores
        # still in original row order. No unscoped argpartition substitution.
        top = hits[np.lexsort((ids[hits], -scores[hits]))[:limit]]
        return [(int(ids[i]), float(scores[i])) for i in top]
    except (OSError, ValueError, TypeError, IndexError, OverflowError, UnicodeError, MemoryError):
        return None
