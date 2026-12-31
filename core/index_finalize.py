"""Prune, compatibility backfills and integrity checks after indexing."""

from __future__ import annotations

import time
from collections.abc import Callable, Container, Sequence
from pathlib import Path

from .extract.dates import find_doc_date
from .group import dhash
from .images import load_image
from .index_stats import IndexStats
from .store import Store
from .symbols import extract_for, language_for

Progress = Callable[[int, int, str, str], None]


def finalize_index(
    store: Store,
    stats: IndexStats,
    prune: bool,
    seen: Container[str] | None,
    roots: Sequence[str | Path],
    progress: Progress | None = None,
) -> None:
    """Run the existing finalize sequence on the single writer Store."""
    started = time.perf_counter()
    if progress:
        # Every file is processed; commit, backfills and sealed sidecar remain.
        progress(stats.scanned, stats.scanned, "finalize", "")
    if prune:
        stats.pruned = store.prune(seen or set(), roots)
    store.commit()
    stats.rehashed = backfill_phash(store)
    stats.symbols += backfill_symbols(store)
    stats.doc_dates = backfill_doc_dates(store)
    store.commit()
    if stats.worker_restarts:
        verify_index_integrity(store, stats)
    if store.sealed:
        # A live BM25 reader can block resealing; the next cold load uses the
        # sidecar fingerprint to discard stale cache data.
        try:
            store.reseal_bm25()
        except Exception as exc:
            stats.errors.append(("bm25seal", f"{type(exc).__name__}: {exc}"))
    stats.timings["finalize"] = time.perf_counter() - started


def verify_index_integrity(store: Store, stats: IndexStats) -> None:
    """Run SQLite's page check after a worker crash, not on every run."""
    try:
        row = store.conn.execute("PRAGMA integrity_check").fetchone()
        stats.integrity = str(row[0]) if row else "no result"
    except Exception as exc:
        stats.integrity = f"{type(exc).__name__}: {exc}"
    if stats.integrity != "ok":
        stats.errors.append(("integrity", stats.integrity))


def backfill_phash(store: Store, limit: int = 100_000) -> int:
    """Give a perceptual hash to images indexed before schema v4."""
    done = 0
    for row in store.missing_phash(limit):
        path = str(row["path"])
        try:
            image = load_image(path)
        except Exception:
            continue
        if image is None:
            continue
        store.set_phash(int(row["id"]), dhash(image))
        done += 1
    return done


_DATE_CURSOR = "doc_date_probe_cursor_v1"


def backfill_doc_dates(store: Store, limit: int = 3000) -> int:
    """Bounded legacy date probes, with durable negative receipts.

    The round-robin cursor controls fairness only; it is not evidence that a
    file was examined. A reused ID or new content hash remains eligible.
    A failed or empty header is unknown, never recorded as a negative result.
    The receipt expires by calendar year because date validity is dynamic.
    """
    if limit <= 0:
        return 0
    try:
        cursor = max(0, int(store.get_meta(_DATE_CURSOR) or 0))
    except (ValueError, TypeError):
        cursor = 0
    rows = store.pending_doc_date_rows(limit, cursor)
    if not rows and cursor:
        rows = store.pending_doc_date_rows(limit, 0)
        cursor = 0
    if not rows:
        return 0  # no-op large index: no transaction, probe or metadata write
    # Serialize the hash/header read with the receipt and cursor publication.
    # A previous writer could have changed the row before the transaction.
    store._begin_write()
    rows = store.pending_doc_date_rows(limit, cursor)
    done = 0
    for row in rows:
        file_id = int(row["id"])
        try:
            header = store.chunk_heads(file_id)
            if not header:
                continue
            doc = find_doc_date(header)
        except Exception:
            continue
        if store.record_doc_date_probe(file_id, row["text_hash"], doc) and doc:
            done += 1
    if rows:
        next_cursor = int(rows[-1]["id"]) if len(rows) == limit else 0
        if str(next_cursor) != (store.get_meta(_DATE_CURSOR) or "0"):
            store.set_meta(_DATE_CURSOR, str(next_cursor))
    return done


def backfill_symbols(store: Store, limit: int = 100_000) -> int:
    """Extract definitions from code files indexed before the symbols table."""
    if store.get_meta("symbols_backfilled"):
        return 0
    done = 0
    for row in store.files_without_symbols(limit):
        path = str(row["path"])
        # The symbol parser deliberately has no rules for many code extensions.
        # An unsupported file cannot contribute a symbol, so do not open it
        # during this legacy one-time backfill (limit/order stay unchanged).
        if language_for(path) is None:
            continue
        try:
            text = Path(path).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        found = extract_for(path, text)
        if found:
            done += store.replace_symbols(int(row["id"]), [symbol.as_tuple() for symbol in found])
    store.set_meta("symbols_backfilled", "1")
    return done
