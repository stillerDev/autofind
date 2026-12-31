"""Bounded query-local eligibility plan and scoped channel execution.

No persistent cache or schema changes. The legacy ranking pipeline remains
the fallback for broad, sealed, unsupported or concurrently changing queries.
"""

from __future__ import annotations

import math
import os
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from . import filevec, nameindex, vault
from .lazynp import np
from .query import ParsedQuery
from .store import Store

MAX_FILES = 1024
MAX_CHUNKS = 4096
MAX_PATH_BYTES = 2 * 1024 * 1024
MAX_DIRS = 8192
MAX_CONTENT_CHARS = 4 * 1024 * 1024
MAX_CONTENT_COMPRESSED = 8 * 1024 * 1024
MAX_VECTOR_BYTES = 2 * 1024 * 1024
_QUERY_ENV = "AUTOFIND_QUERY_PLAN"


def enabled() -> bool:
    return os.environ.get(_QUERY_ENV, "0").strip().lower() in {"1", "true", "yes", "on"}


def _stamp(store: Store) -> tuple | None:
    if (
        not store.readonly
        or store.conn.in_transaction
        or vault.current() is not None
        or store.sealed
        or store.get_meta("sealed") not in (None, "0")
    ):
        return None
    info = store.path.stat()
    identity = (str(store.path.resolve()), info.st_dev, info.st_ino)
    opened_identity = getattr(store, "_packed_file_identity", identity)
    if identity != opened_identity:
        return None
    return (
        identity,
        store.conn.execute("PRAGMA data_version").fetchone()[0],
        store.conn.execute("PRAGMA schema_version").fetchone()[0],
        store.get_meta("bm25_content_revision"),
        store.get_meta("name_path_revision"),
    )


@dataclass(frozen=True)
class BoundedQueryPlan:
    """Immutable eligible metadata rows and complete bounded chunk map."""

    stamp: tuple
    rows: tuple[sqlite3.Row, ...]
    file_ids: frozenset[int]
    chunk_files: Mapping[int, int]

    def fresh(self, store: Store) -> bool:
        try:
            return self.stamp == _stamp(store)
        except (sqlite3.Error, OSError, TypeError, ValueError):
            return False


class PlanDeclined(RuntimeError):
    """The bounded strategy cannot provide sufficient strict evidence."""


@dataclass
class Retrieved:
    lexical: list[tuple[int, float]]
    typo: list[tuple[int, float]]
    vector: list[tuple[int, float]]
    fuzzy: list[tuple[int, float]]


def supports(
    parsed: ParsedQuery,
    *,
    doc_dates: bool,
    channels: Sequence[str],
    fuzzy_fast: bool | None,
    deferred: bool,
) -> bool:
    # Keep evaluation ablations, full/exhaustive, phrase/content verification,
    # explicit cold-row fuzzy, sealed and personal/symbol/regex filters on the
    # established path. This plan targets ordinary ranked keyword + metadata.
    return bool(
        enabled()
        and deferred
        and fuzzy_fast is not False
        and not doc_dates
        and parsed.mode == "ranked"
        and (
            (
                parsed.text
                and not parsed.content_text
                and all(not t.phrase and t.field == "any" for t in parsed.terms)
            )
            or (
                parsed.content_text
                and not parsed.text
                and all(not t.phrase and t.field == "content" for t in parsed.terms)
            )
        )
        and set(channels) == {"bm25", "vector", "fuzzy"}
        and any((parsed.size, parsed.modified, parsed.kinds, parsed.in_paths))
        and not any(
            (
                parsed.regexes,
                parsed.not_regexes,
                parsed.not_contents,
                getattr(parsed, "not_content_phrases", ()),
                getattr(parsed, "not_phrases", ()),
                parsed.symbols,
                parsed.tags,
                parsed.collections,
                parsed.ocr_terms,
                parsed.email_from,
                parsed.email_subject,
            )
        )
    )


def _directory_scope(store: Store, prefixes: Sequence[str]) -> list[int] | None:
    """Conservative possible directories for canonical in: filters.

    files.path is dirs.path + backslash + file_rows.name. A directory can be
    inside the prefix, or be a parent of a possibly matching file. Canonical
    ParsedQuery.matches resolves true file boundaries afterwards. No SQL LOWER
    or stale path index is used, including for non-ASCII paths.
    """
    wanted = [prefix.lower().rstrip("\\/") for prefix in prefixes]
    wanted = [prefix for prefix in wanted if prefix]
    if not wanted:
        return None
    # More than MAX_DIRS always declines the bounded directory plan. Let
    # SQLite check that cheap row budget before decoding/lowercasing paths.
    if store.conn.execute("SELECT 1 FROM dirs LIMIT 1 OFFSET ?", (MAX_DIRS,)).fetchone():
        return None
    ids = []
    for scanned, (dir_id, path) in enumerate(
        store.conn.execute(
            "SELECT dir_id,path FROM dirs ORDER BY dir_id LIMIT ?", (MAX_DIRS + 1,)
        ),
        1,
    ):
        if scanned > MAX_DIRS:
            return None
        head = (path + "\\").lower()
        if all(
            head == prefix
            or prefix.startswith(head)
            or (head.startswith(prefix) and head[len(prefix)] in "\\/")
            for prefix in wanted
        ):
            ids.append(int(dir_id))
            if len(ids) > MAX_FILES:
                return None
    return ids


def _bounded_content(store: Store, files: frozenset[int]) -> bool:
    """Prevent newly enlarged explicit-content pools pinning large decoded text."""
    raw = compressed = 0
    ids = sorted(files)
    for start in range(0, len(ids), 500):
        batch = ids[start : start + 500]
        marks = ",".join("?" * len(batch))
        for chars, size, block in store.conn.execute(
            "SELECT COALESCE(t.raw_len,0),COALESCE(length(t.data),0),"
            "COALESCE(t.block_size,16384) FROM files f LEFT JOIN file_texts t ON t.hash=f.text_hash "
            f"WHERE f.id IN ({marks})",
            batch,
        ):
            if not (
                0 <= chars <= 256 * 1024
                and 0 <= size <= 2 * 1024 * 1024
                and block == 16384
            ):
                return False
            raw += chars
            compressed += size
            if raw > MAX_CONTENT_CHARS or compressed > MAX_CONTENT_COMPRESSED:
                return False
    return True

def _coarse_over_limit(store: Store, conditions: Sequence[str], args: Sequence[Any],
                       limit: int) -> bool:
    """Prove an over-budget coarse scope cheaply, without reading path rows."""
    # Do not count the entire index for a rare type/date/size predicate.
    # An unfiltered bounded metadata sample can only prove an excess; if it
    # cannot, leave the original eligible-row scan untouched. Directory
    # batches already use their indexed IDs and need no extra sample.
    if any(condition.startswith("dir_id ") for condition in conditions):
        return False
    where = " AND ".join(conditions)
    sample_size = min(2048, 2 * (limit + 1))
    try:
        sample = store.conn.execute(
            "SELECT COUNT(*) FROM (SELECT size,mtime,kind FROM file_rows "
            "ORDER BY id LIMIT ?) WHERE " + where,
            (sample_size, *args),
        ).fetchone()[0]
    except sqlite3.OperationalError:
        return False  # legacy schema: continue through the established path
    if sample <= limit:
        return False
    # Confirm on the canonical view: external orphan records in the backing
    # table must not cause a valid bounded plan to be declined.
    return store.conn.execute(
        "SELECT COUNT(*) FROM (SELECT 1 FROM files WHERE " + where + " LIMIT ?)",
        (*args, limit + 1),
    ).fetchone()[0] > limit


def build(
    store: Store, parsed: ParsedQuery, *, since: float | None = None
) -> BoundedQueryPlan | None:
    """Prepare a bounded exact metadata scope or decline without mutation.

    The SQL coarse bounds only reject provably ineligible rows; the canonical
    ParsedQuery.matches remains the final metadata authority.
    """
    try:
        key = _stamp(store)
        if key is None:
            return None
        clauses: list[str] = []
        params: list[Any] = []
        for field, interval in (("size", parsed.size), ("mtime", parsed.modified)):
            if interval is None:
                continue
            for op, value in ((">=", interval.low), ("<=", interval.high)):
                if value is not None:
                    if not math.isfinite(value):
                        return None
                    clauses.append(f"{field} {op} ?")
                    params.append(value)
        if since is not None:
            if not math.isfinite(since):
                return None
            clauses.append("mtime >= ?")
            params.append(since)
        if parsed.kinds:
            kinds = sorted(parsed.kinds)
            clauses.append("kind IN (" + ",".join("?" * len(kinds)) + ")")
            params.extend(kinds)
        if not clauses and not parsed.in_paths:
            return None
        selected: list[sqlite3.Row] = []
        path_bytes = 0
        store.conn.execute("BEGIN")
        try:
            if store.get_meta("sealed") not in (None, "0"):
                return None
            # Coarse SQL rows come from the same SQLite snapshot. Optional
            # directory-id pushdown is exact-safe and bounded.
            dir_ids = (
                _directory_scope(store, parsed.in_paths) if parsed.in_paths else None
            )
            if dir_ids is None and not clauses:
                return None
            projection = (
                "SELECT id,path,name,char_mask,kind,size,mtime FROM files WHERE "
            )
            batches = (
                [None]
                if dir_ids is None
                else [dir_ids[i : i + 500] for i in range(0, len(dir_ids), 500)]
            )
            scanned = 0
            for batch in batches:
                conditions = list(clauses)
                args = list(params)
                if batch is not None:
                    conditions.append("dir_id IN (" + ",".join("?" * len(batch)) + ")")
                    args.extend(batch)
                if _coarse_over_limit(store, conditions, args, MAX_FILES - scanned):
                    return None
                query = projection + " AND ".join(conditions) + " ORDER BY id LIMIT ?"
                for row in store.conn.execute(query, (*args, MAX_FILES - scanned + 1)):
                    scanned += 1
                    if scanned > MAX_FILES:
                        return None
                    if not parsed.matches(
                        row["path"], row["kind"], int(row["size"]), float(row["mtime"])
                    ):
                        continue
                    if since is not None and float(row["mtime"]) < since:
                        continue
                    path_bytes += 4 * (len(row["path"]) + len(row["name"] or ""))
                    if path_bytes > MAX_PATH_BYTES:
                        return None
                    selected.append(row)
            files = frozenset(int(row["id"]) for row in selected)
            if parsed.content_text and not _bounded_content(store, files):
                return None
            chunk_files: dict[int, int] = {}
            other = sorted(files)
            for start in range(0, len(other), 500):
                batch = other[start : start + 500]
                marks = ",".join("?" * len(batch))
                for row in store.conn.execute(
                    f"SELECT id,file_id FROM chunks WHERE file_id IN ({marks}) LIMIT ?",
                    (*batch, MAX_CHUNKS - len(chunk_files) + 1),
                ):
                    chunk_files[int(row[0])] = int(row[1])
                    if len(chunk_files) > MAX_CHUNKS:
                        return None
        finally:
            store.conn.rollback()
        if _stamp(store) != key:
            return None
        return BoundedQueryPlan(
            key,
            tuple(sorted(selected, key=lambda row: int(row["id"]))),
            files,
            MappingProxyType(chunk_files),
        )
    except (sqlite3.Error, OSError, TypeError, ValueError, MemoryError):
        return None


def _scoped_vectors(
    store: Store,
    embedder: Any,
    text: str,
    eligible: set[int] | frozenset[int],
    limit: int,
) -> list[tuple[int, float]]:
    if not eligible or not text or limit <= 0:
        return []
    if not store.vector_is_file_level:
        raise PlanDeclined("unsupported vector layout")
    packed_size = filevec.packed_size(store.dim)
    if packed_size <= 0 or len(eligible) * packed_size > MAX_VECTOR_BYTES:
        raise PlanDeclined("vector scope exceeds budget")
    # Read only scoped packed rows. A 100k-file global vector cache is neither
    # needed nor populated by this short, bounded execution. No new cache.
    rows: list[sqlite3.Row] = []
    ids = sorted(eligible)
    for start in range(0, len(ids), 500):
        batch = ids[start : start + 500]
        marks = ",".join("?" * len(batch))
        rows.extend(
            store.conn.execute(
                "SELECT file_id,bits FROM file_vectors WHERE dim=? AND length(bits)=? "
                f"AND file_id IN ({marks}) ORDER BY file_id",
                (store.dim, packed_size, *batch),
            )
        )
    if not rows:
        return []
    selected = np.fromiter(
        (int(row[0]) for row in rows), dtype=np.int64, count=len(rows)
    )
    bits = np.frombuffer(b"".join(row[1] for row in rows), dtype=np.uint8).reshape(
        len(rows), packed_size
    )
    query = embedder.encode_query(text)
    if packed_size * 8 < int(query.shape[0]):
        return []
    scores = filevec.lut_scores(bits, query)
    # Scope is bounded; deterministic ties, no global top-k discarded slots.
    top = np.lexsort((selected, -scores))[:limit]
    return [(int(selected[i]), float(scores[i])) for i in top]


def execute(
    plan: BoundedQueryPlan,
    store: Store,
    embedder: Any,
    text: str,
    fuzzy_text: str,
    pool: int,
    strict_query: str | None,
) -> Retrieved:
    """Retrieve within the fixed scope; hashed vectors only rescore evidence."""
    if not plan.file_ids:
        return Retrieved([], [], [], [])
    scope = set(plan.file_ids)
    # Rank every available scoped chunk to prevent repeated chunks of one
    # document consuming all nomination slots. No unbounded global widening.
    # Bounded unsealed scopes use the existing FTS scoped backend directly.
    # This avoids waking/building/loading the whole global RAM ranker for a
    # few hundred files. Broad, sealed and ordinary searches still use the
    # original warm/native selection. FTS scores use global corpus statistics.
    lexical = (
        store.bm25_scoped(strict_query, len(plan.chunk_files), scope)
        if strict_query and plan.chunk_files
        else []
    )
    if len(text.split()) > 1 and len(lexical) < 3:
        # Never expand a thin multiword conjunction into all scoped partial
        # matches; preserve legacy widening/ranking for that situation.
        raise PlanDeclined("thin strict multiword scope")
    # The backend may conservatively fall back to global retrieval; ensure no
    # resulting row can escape the plan in that case.
    lexical = [hit for hit in lexical if hit[0] in plan.chunk_files]
    typo = []
    if len(lexical) < 3 and text:
        typo = [
            hit
            for hit in store.bm25_typo(text, min(pool, 25))
            if hit[0] in plan.chunk_files
        ]
    fuzzy = (
        nameindex.NameIndex.from_rows(plan.rows).search(fuzzy_text, len(scope))
        if fuzzy_text
        else []
    )
    if getattr(embedder, "semantic", False):
        vector = _scoped_vectors(
            store, embedder, text, plan.file_ids, min(pool, len(scope))
        )
    else:
        # Hash collisions never independently nominate a new file in this
        # strategy. Lexical/fuzzy evidence is already from the scoped corpus;
        # typo-only rows still undergo their existing later text verifier.
        evidence = {plan.chunk_files[chunk_id] for chunk_id, _ in lexical}
        evidence.update(fid for fid, _ in fuzzy)
        vector = _scoped_vectors(store, embedder, text, evidence, len(evidence))
    return Retrieved(lexical, typo, vector, fuzzy)
