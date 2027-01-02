"""Shared SQLite loader for packed per-file vector rows."""

from __future__ import annotations

import os
import sqlite3
import threading
import uuid
from array import array
from collections.abc import Callable
from io import BytesIO
from itertools import chain
from typing import Any

from .lazynp import np

CACHE: dict[str, Any] = {"key": None, "ids": None, "bits": None}
LOCK = threading.Lock()
_STREAM_AUTO_ROWS = 16_384
_STALE_EVICT_MIN_BYTES = 8 * 1024 * 1024


REVISION_KEY = "file_vector_revision"
EPOCH_KEY = "file_vector_epoch"
TRIGGERS = {
    f"af_filevec_revision_{event.lower()}": (
        f"CREATE TRIGGER af_filevec_revision_{event.lower()} AFTER {event} ON file_vectors "
        "BEGIN UPDATE meta SET value=CAST(CAST(value AS INTEGER)+1 AS TEXT) "
        "WHERE key='file_vector_revision'; END"
    ) for event in ("INSERT", "UPDATE", "DELETE")
}


def revision_enabled() -> bool:
    return os.environ.get("AUTOFIND_VECTOR_REVISION", "0").strip().lower() in {"1", "true", "yes", "on"}


def _trigger_rows(conn: sqlite3.Connection) -> dict[str, str]:
    marks = ",".join("?" for _ in TRIGGERS)
    return {str(row[0]): str(row[1]) for row in conn.execute(
        f"SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name IN ({marks})", tuple(TRIGGERS)
    )}


def install_revision_tracking(conn: sqlite3.Connection) -> None:
    """Install additive triggers only from an already-writable Store, no upgrade."""
    if not revision_enabled():
        return
    try:
        found = _trigger_rows(conn)
        markers = dict(conn.execute("SELECT key,value FROM meta WHERE key IN (?,?)", (EPOCH_KEY, REVISION_KEY)))
        if found == TRIGGERS and markers.get(EPOCH_KEY) and markers.get(REVISION_KEY) is not None:
            return
        if any(TRIGGERS[name] != sql for name, sql in found.items()):
            return  # never replace a user-created trigger with the same name
        conn.execute("SAVEPOINT af_filevec_install")
        try:
            # A missing marker or trigger makes a new epoch mandatory. Every
            # subsequent vector mutation (including external SQL and cascades)
            # changes the revision in the same transaction as the vector row.
            conn.executemany("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             [(EPOCH_KEY, uuid.uuid4().hex), (REVISION_KEY, "0")])
            for name, sql in TRIGGERS.items():
                if name not in found:
                    conn.execute(sql)
            conn.execute("RELEASE af_filevec_install")
        except sqlite3.Error:
            conn.execute("ROLLBACK TO af_filevec_install")
            conn.execute("RELEASE af_filevec_install")
    except sqlite3.Error:
        # Old/read-only/corrupt schemas fall back to the established stamp path.
        pass


def revision_token(conn: sqlite3.Connection) -> tuple | None:
    """Return a proven transactional vector-generation token, or None."""
    try:
        # The schema cookie catches table/trigger replacement and SQLite backup
        # over a database. Markers and seal state use one SQL read snapshot.
        row = conn.execute(
            "SELECT (SELECT schema_version FROM pragma_schema_version), "
            "(SELECT value FROM meta WHERE key='file_vector_epoch'), "
            "(SELECT value FROM meta WHERE key='file_vector_revision'), "
            "(SELECT value FROM meta WHERE key='sealed')"
        ).fetchone()
        if not row or not row[1] or row[2] is None or row[3] not in (None, "0"):
            return None
        if _trigger_rows(conn) != TRIGGERS:
            return None
        if int(conn.execute("PRAGMA schema_version").fetchone()[0]) != int(row[0]):
            return None
        revision = int(row[2])
        return (int(row[0]), str(row[1]), revision) if 0 <= revision < 2**63 - 1 else None
    except (sqlite3.Error, TypeError, ValueError):
        return None


def clear() -> None:
    with LOCK:
        CACHE.update(key=None, ids=None, bits=None)


def _supersedes_vector_key(old: tuple, new: tuple) -> bool:
    """Prove this is a newer committed generation of the same scoped cache.

    Different readers/profiles, schema or epoch changes, and opaque/unverified
    keys retain the existing replacement path. Never regress to an older token.
    """
    if len(old) == len(new) == 7 and old[0] == new[0] == "filevec-revision":
        return old[:-1] == new[:-1] and type(old[-1]) is type(new[-1]) is int and new[-1] > old[-1]
    if len(old) == len(new) == 6 and old[0] == new[0] == "filevec-reader":
        return (old[:4] == new[:4] and all(type(n) is int for n in (*old[4:], *new[4:]))
                and all(a <= b for a, b in zip(old[4:], new[4:])) and old[4:] != new[4:])
    if len(old) == len(new) == 3 and old[:2] == new[:2] and old[0] == "filevec-clock":
        before, after = old[2], new[2]
        if (isinstance(before, tuple) and isinstance(after, tuple)
                and len(before) == len(after) == 7 and before[:6] == after[:6]
                and before[4] is False and before[5] == "vectors"
                and type(before[6]) is type(after[6]) is int):
            return after[6] > before[6]
    return False


def _evict_superseded_vector_cache(key: tuple | None) -> None:
    """Drop only the cache's old ownership, never another query's arrays."""
    old = CACHE["key"]
    if (os.environ.get("AUTOFIND_EVICT_STALE_FILEVECS", "0") == "1"
            and key is not None and isinstance(old, tuple)
            and CACHE["bits"] is not None and CACHE["bits"].nbytes >= _STALE_EVICT_MIN_BYTES
            and _supersedes_vector_key(old, key)):
        CACHE.update(key=None, ids=None, bits=None)


def load_file_vectors(
    conn: sqlite3.Connection,
    key: tuple | None,
    dim: int,
    verify: Callable[[], tuple | None] | None = None,
) -> tuple[Any, Any, bool]:
    """Return shared packed rows and whether this call populated the cache."""
    with LOCK:
        if key is not None and CACHE["key"] == key and CACHE["bits"] is not None:
            return CACHE["ids"], CACHE["bits"], False
        # An immutable old array can overlap a complete new allocation. A
        # proven newer committed generation cannot use it; concurrent callers
        # keep their own references until they finish. Publication below still
        # rechecks the supplied token exactly as before.
        if verify is not None:
            _evict_superseded_vector_cache(key)
        cursor = conn.cursor()
        try:
            # These rows use positional access only. Avoid allocating 100k
            # sqlite.Row wrappers without mutating the shared connection.
            cursor.row_factory = None
            cursor.execute(
                "SELECT file_id, bits FROM file_vectors WHERE dim = ? ORDER BY file_id",
                (int(dim),),
            )
            # Probe only the initial cursor batch instead of a separate COUNT
            # whose snapshot might differ. Explicit 0/1 keep their meanings.
            mode = os.environ.get("AUTOFIND_STREAM_FILE_VECTORS", "auto")
            prefix = cursor.fetchmany(_STREAM_AUTO_ROWS) if mode == "auto" else []
            stream = mode == "1" or (mode == "auto" and len(prefix) >= _STREAM_AUTO_ROWS)
            if stream:
                # Consume the current cursor snapshot exactly once. BytesIO
                # can expose its private buffer as immutable bytes on CPython,
                # avoiding an unconditional full-size bytearray-to-bytes copy.
                identifiers = array("q")
                rows_to_pack = chain(prefix, cursor)
                del prefix
                with BytesIO() as packed:
                    for file_id, blob in rows_to_pack:
                        identifiers.append(int(file_id))
                        packed.write(blob)
                    data = packed.getvalue()
                if identifiers:
                    ids = np.frombuffer(identifiers, dtype=np.int64)
                    bits = np.frombuffer(data, dtype=np.uint8).reshape(len(identifiers), -1)
                else:
                    ids = np.zeros(0, dtype=np.int64)
                    bits = np.zeros((0, 0), dtype=np.uint8)
            else:
                rows = prefix if mode == "auto" else cursor.fetchall()
                if not rows:
                    ids = np.zeros(0, dtype=np.int64)
                    bits = np.zeros((0, 0), dtype=np.uint8)
                else:
                    ids = np.fromiter(
                        (int(row[0]) for row in rows), dtype=np.int64, count=len(rows)
                    )
                    bits = np.frombuffer(
                        b"".join(row[1] for row in rows), dtype=np.uint8
                    ).reshape(len(rows), -1)
        finally:
            cursor.close()
        ids.setflags(write=False)
        bits.setflags(write=False)
        # A concurrent commit may have changed the generation while rows were
        # read. Return the snapshot for this request, but never mislabel it as
        # the previous cache generation. A subsequent query reloads safely.
        if key is not None and (verify is None or verify() == key):
            CACHE.update(key=key, ids=ids, bits=bits)
            return ids, bits, True
        return ids, bits, False
