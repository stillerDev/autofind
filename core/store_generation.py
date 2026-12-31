"""Transactional, opt-in domain clocks for rebuildable index/cache generations.

Only a normal writable Store installs tracking. Every trigger executes in the
same SQLite transaction as the mutation, including cascades/external SQL and
rollback. Readers never migrate a database merely to get a fast cache token.
Tokens are opaque tuples; compare equality, never order across DB identities.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import uuid
from pathlib import Path

TABLE = "autofind_generation_v1"
DOMAINS = ("names", "content", "vectors", "aux", "personal", "history")
TABLE_SQL = (
    f"CREATE TABLE {TABLE}(id INTEGER PRIMARY KEY CHECK(id=1),epoch TEXT NOT NULL,"
    + ",".join(f"{name} INTEGER NOT NULL CHECK(typeof({name})='integer' AND {name}>=0)" for name in DOMAINS)
    + ")"
)
# Optional v2 keeps the original durable counters and adds one guarded
# writer-batch bit. An active persisted row is deliberately NOT a valid token.
ACTIVE_SQL = "active INTEGER NOT NULL DEFAULT 0 CHECK(active IN (0,1))"
TABLE_SQL_V2 = TABLE_SQL[:-1] + ", " + ACTIVE_SQL + ")"

# Do not overload the content counter with optional history/usage writes. All
# tables that influence a result page participate; field-specific file-row
# updates avoid rebuilding content on a file mtime change.
_SIMPLE = {
    "dirs": ("names", "content"),
    "file_texts": ("content",), "chunks": ("content",),
    "file_vectors": ("vectors",),
    "images": ("aux",), "vectors": ("aux",), "symbols": ("aux",),
    "usage": ("personal",), "pins": ("personal",), "saved": ("personal",),
    "aliases": ("personal",), "tags": ("personal",), "notes": ("personal",),
    "tag_colors": ("personal",), "collections": ("personal",), "collection_files": ("personal",),
    "recent_searches": ("history",),
}


def _build_triggers(batch_guard: bool = False) -> dict[str, str]:
    triggers = {}

    def add(table: str, event: str, sets: str, when: str = "") -> None:
        name = f"af_gen1_{table}_{event.lower()}"
        if batch_guard and table not in ("meta", "recent_searches") and "personal" not in _SIMPLE.get(table, ()):
            # Index counters were preadvanced under BEGIN IMMEDIATE. External
            # writers cannot enter while this transaction owns SQLite's lock.
            # COALESCE fails open for a malformed/missing row.
            inactive = f"COALESCE((SELECT active FROM {TABLE} WHERE id=1),0)<>1"
            when = f"({when}) AND {inactive}" if when else inactive
        predicate = f" WHEN {when}" if when else ""
        triggers[name] = f"CREATE TRIGGER {name} AFTER {event} ON {table}{predicate} BEGIN UPDATE {TABLE} SET {sets} WHERE id=1; END"

    for table, domains in _SIMPLE.items():
        for event in ("INSERT", "UPDATE", "DELETE"):
            add(table, event, ",".join(f"{d}={d}+1" for d in domains))
    for event in ("INSERT", "DELETE"):
        add("file_rows", event, "names=names+1,content=content+1")
    # Any path, name, or result metadata mutation invalidates names/result.
    # text_hash and identity/membership mutations invalidate stored text mapping.
    names = " OR ".join(f"OLD.{col} IS NOT NEW.{col}" for col in (
        "id", "dir_id", "name", "char_mask", "size", "mtime", "sha256", "kind", "doc_date", "indexed_at"
    ))
    content = " OR ".join(f"OLD.{col} IS NOT NEW.{col}" for col in ("id", "dir_id", "text_hash"))
    add("file_rows", "UPDATE", f"names=names+CASE WHEN {names} THEN 1 ELSE 0 END,"
        f"content=content+CASE WHEN {content} THEN 1 ELSE 0 END", f"({names}) OR ({content})")
    # Seal/unseal and embedding space transitions must invalidate a token even
    # on an empty corpus and even when the persisted flag later returns to 0.
    keys = "('sealed','embedder','dim','fts_delete','fts_v9')"
    for event, when in (("INSERT", f"NEW.key IN {keys}"), ("DELETE", f"OLD.key IN {keys}"),
                        ("UPDATE", f"(OLD.key IN {keys} OR NEW.key IN {keys}) AND (OLD.key IS NOT NEW.key OR OLD.value IS NOT NEW.value)")):
        add("meta", event, "names=names+1,content=content+1,vectors=vectors+1,aux=aux+1,personal=personal+1", when)
    return triggers


TRIGGERS = _build_triggers()
TRIGGERS_V2 = _build_triggers(batch_guard=True)
_VERIFIED_LOCK = threading.Lock()
# One exact verified schema per process; no accumulating path/DB generations.
_VERIFIED: tuple | None = None


def enabled() -> bool:
    return os.environ.get("AUTOFIND_GENERATION_CLOCK", "0").strip().lower() in {"1", "true", "yes", "on"}


def batch_enabled() -> bool:
    return enabled() and os.environ.get("AUTOFIND_GENERATION_BATCH", "0").strip().lower() in {"1", "true", "yes", "on"}


def file_identity(path: str | Path) -> tuple | None:
    try:
        path = Path(path)
        facts = path.stat()
        dev, ino = int(facts.st_dev), int(facts.st_ino)
        return (str(path.resolve()), dev, ino) if 0 <= dev < 2**128 and 0 < ino < 2**128 else None
    except (OSError, ValueError):
        return None


def _table_sql(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone()
    return str(row[0]) if row else None


def tracking_present(conn: sqlite3.Connection) -> bool:
    """True for tracked or unreadable schema; false for clearly legacy schema."""
    if not enabled():
        return False
    try:
        return _table_sql(conn) is not None
    except sqlite3.Error:
        return True


def _trigger_rows(conn: sqlite3.Connection) -> dict[str, str]:
    marks = ",".join("?" for _ in TRIGGERS)
    return {str(row[0]): str(row[1]) for row in conn.execute(
        f"SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name IN ({marks})", tuple(TRIGGERS)
    )}


def install(conn: sqlite3.Connection) -> int | None:
    """Install or repair owned tracking only in a normal writable Store.

    Migrate v1 to v2 solely on explicit batch opt-in. Old v1 readers reject
    changed schema/trigger proof, old writers still fire v2 triggers at active=0.
    Disabling batching never downgrades or removes tracking.
    """
    if not enabled():
        return None
    try:
        table_sql = _table_sql(conn)
        found = _trigger_rows(conn)
        version = 2 if table_sql == TABLE_SQL_V2 else 1
        expected = TRIGGERS_V2 if version == 2 else TRIGGERS
        if table_sql not in (None, TABLE_SQL, TABLE_SQL_V2) or any(expected[name] != sql for name, sql in found.items()):
            return None
        target = 2 if version == 2 or batch_enabled() else 1
        if table_sql is not None and found == expected and version == target:
            fields = "epoch,active" if version == 2 else "epoch,0"
            row = conn.execute(f"SELECT {fields} FROM {TABLE} WHERE id=1").fetchone()
            if row and row[0] and row[1] == 0:
                return version
        conn.execute("SAVEPOINT af_gen1_install")
        try:
            if table_sql is None:
                conn.execute(TABLE_SQL_V2 if target == 2 else TABLE_SQL)
            elif version == 1 and target == 2:
                # ALTER only our exact v1 tracking table. Replace only the
                # verified, owned v1 triggers, not arbitrary user schema.
                conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN {ACTIVE_SQL}")
                for name in found:
                    conn.execute(f"DROP TRIGGER {name}")
                found = {}
            # Missing trigger/marker, v2 upgrade, or a guard committed by an
            # abnormal raw commit all force a fresh epoch. No stale token can
            # survive an interval where the proof was unavailable.
            conn.execute(f"INSERT OR REPLACE INTO {TABLE}(id,epoch,{','.join(DOMAINS)}) VALUES(1,?,0,0,0,0,0,0)", (uuid.uuid4().hex,))
            for name, sql in (TRIGGERS_V2 if target == 2 else TRIGGERS).items():
                if name not in found:
                    conn.execute(sql)
            conn.execute("RELEASE af_gen1_install")
            return target
        except sqlite3.Error:
            conn.execute("ROLLBACK TO af_gen1_install")
            conn.execute("RELEASE af_gen1_install")
    except sqlite3.Error:
        pass
    return None


def begin_batch(conn: sqlite3.Connection) -> bool:
    """Called only just after Store's own BEGIN IMMEDIATE on verified v2.

    Pre-advance all index domains before opening the guard. If a caller
    bypasses Store.commit and persists active=1, no token is issued until
    recovery; even a late clear cannot revive any pre-batch cache generation.
    Personal, history and seal/meta changes still fire their normal triggers.
    """
    if not batch_enabled() or not conn.in_transaction:
        return False
    try:
        cursor = conn.execute(
            f"UPDATE {TABLE} SET active=1,names=names+1,content=content+1,vectors=vectors+1,aux=aux+1 WHERE id=1 AND active=0"
        )
        if cursor.rowcount == 1:
            return True
        # BEGIN IMMEDIATE started a new transaction, so active=1 here was
        # already persisted by an abnormal writer path. Rotate its epoch.
        cursor = conn.execute(
            f"UPDATE {TABLE} SET epoch=?,active=1,names=names+1,content=content+1,vectors=vectors+1,aux=aux+1 WHERE id=1 AND active=1",
            (uuid.uuid4().hex,),
        )
        return cursor.rowcount == 1
    except sqlite3.Error:
        return False  # proof unavailable: ordinary writes or fail-closed read


def finish_batch(conn: sqlite3.Connection) -> None:
    """Release the owned guard inside the same transaction, before COMMIT."""
    conn.execute(f"UPDATE {TABLE} SET active=0 WHERE id=1 AND active=1")


def read_token(conn: sqlite3.Connection, path: str | Path, domain: str,
               expected_identity: tuple | None = None) -> tuple | None:
    """Return a committed domain token or None. `result` excludes history only.

    Caller should pass the identity captured with its DB connection; no token
    for ambiguous in-transaction snapshots or a replaced file. Persisted seal
    state is in the token; plaintext users must still apply vault guards.
    """
    global _VERIFIED
    if not enabled() or conn.in_transaction or domain not in (*DOMAINS, "result"):
        return None
    identity = file_identity(path)
    if identity is None or (expected_identity is not None and identity != expected_identity):
        return None
    try:
        row = conn.execute(
            f"SELECT (SELECT schema_version FROM pragma_schema_version),g.* ,"
            f"(SELECT value FROM meta WHERE key='sealed') FROM {TABLE} g WHERE id=1"
        ).fetchone()
        if row is None or len(row) not in (10, 11) or row[1] != 1 or row[-1] not in (None, "0", "1"):
            return None
        version = 2 if len(row) == 11 else 1
        if version == 2 and row[9] != 0:
            return None  # active must be invisible to all other normal readers
        schema, epoch = int(row[0]), str(row[2])
        if uuid.UUID(hex=epoch).hex != epoch:  # malformed marker cannot certify a generation
            return None
        counters = tuple(row[3:9])
        if len(counters) != len(DOMAINS) or any(type(v) is not int or not 0 <= v < 2**63 - 1 for v in counters):
            return None
        schema_key = (identity, schema, version)
        with _VERIFIED_LOCK:
            if _VERIFIED != schema_key:
                if (_table_sql(conn) != (TABLE_SQL_V2 if version == 2 else TABLE_SQL)
                        or _trigger_rows(conn) != (TRIGGERS_V2 if version == 2 else TRIGGERS)):
                    return None
                if int(conn.execute("PRAGMA schema_version").fetchone()[0]) != schema:
                    return None
                _VERIFIED = schema_key
        if file_identity(path) != identity:
            return None
        selected = counters[:-1] if domain == "result" else (counters[DOMAINS.index(domain)],)
        return ("afgen1", identity, schema, epoch, row[-1] == "1", domain, *selected)
    except (sqlite3.Error, TypeError, ValueError, OverflowError):
        return None


def fingerprint_words(token: tuple) -> tuple[int, ...]:
    """Exact numeric identity for existing npz/segment sidecars (no float loss).

    32-bit words encode device/inode/UUID/counter/schema cookie. Values stay
    exact under old np.float64 metadata and new np.int64 metadata. File path is
    already the sidecar's path; resolved device/inode distinguish replacement.
    """
    def words(value: int, n: int) -> tuple[int, ...]:
        if value < 0 or value >= (1 << (32*n)):
            raise ValueError("unsupported generation identity integer")
        return tuple((value >> (32*i)) & 0xFFFFFFFF for i in range(n))

    identity = token[1]
    return (0x41464731, *words(identity[1], 4), *words(identity[2], 4),
            *words(token[2], 2), *words(uuid.UUID(hex=token[3]).int, 4), int(token[4]),
            DOMAINS.index(token[5]), *words(token[6], 2))
