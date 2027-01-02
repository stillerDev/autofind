"""Local HTTP API and static UI server.

Stdlib only: ThreadingHTTPServer, no FastAPI. The plan names FastAPI, but the
deliverable that matters is a UI that starts with one command and no install
step; the routes are the same, so swapping the server later is a contained
change.

Bound to 127.0.0.1 and the Host header is checked, which closes the trivial
DNS-rebinding path to the index. File-open endpoints take an index id, never a
raw path, so a page cannot ask us to open something we never scanned.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from functools import lru_cache, wraps
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, unquote, urlparse

import numpy as np

from . import (
    DEFAULT_PORT,  # one definition in core/__init__.py, re-exported
    autostart,
    system_status,
    vault_service,
)
from . import vault as vault_mod
from .__version__ import __version__ as _APP_VERSION
from .appstate import AppState
from .config import (
    MAX_PATH_CHARS,
    MAX_TEXT_FIELD_CHARS,
    IndexConfig,
    default_home,
    mark_onboarding_done,
    normalise_patterns,
    onboarding_done,
    portable_status,
    read_index_rules,
    reset_onboarding,
    save_index_rules,
)
from .connect import token as mcp_token
from .custom_types import coerce_types, find_type, read_types, save_types
from .embed import get_embedder, get_visual_embedder
from .hotkeys import (
    DEFAULTS as HOTKEY_DEFAULTS,
)
from .hotkeys import (
    coerce_hotkeys,
    read_hotkeys,
    read_native_status,
    save_hotkeys,
)
from .hotkeys import (
    conflicts as hotkey_conflicts,
)
from .logger import Logger
from .memguard import SoftLimit
from .nameindex import NAME_CACHE
from .personal import expand_aliases
from .privacy import indexed_sensitive
from .query import ParsedQuery, Range, understand
from .scanner import dedupe_roots
from .search import search_page, visual_text_search
from .server_lifetime import ManagedHTTPServer, ProfileRelease, ServerLifetime
from .store import Store, VectorCache, bm25_response_token, clear_bm25_cache, clear_text_caches
from .store_personal import save_search_query

# Keep the existing internal state handles available to local API tests while
# the service owns their lifecycle.
_SEAL = vault_service.SEAL_STATE
_SEAL_LOCK = vault_service.SEAL_LOCK

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
# bind may fall back to a nearby free port; callers must use
# server.server_address[1], never the DEFAULT_PORT constant.
MCP_LOCK = threading.Lock()
INDEX_OPERATIONS_LOCK = threading.Lock()
SCREEN_MEMORY_LOCK = threading.Lock()
_INDEX_ACCESS_LOCK = threading.Lock()
_active_index_accesses = 0
_seal_reserved = False
_OWNER_LOCK = threading.Lock()
_active_lifetime: ServerLifetime | None = None


@contextmanager
def _index_access():
    """Track independent index users without serializing normal read requests."""
    global _active_index_accesses
    with _INDEX_ACCESS_LOCK, _SEAL_LOCK:
        allowed = not (_seal_reserved or _SEAL["working"])
        if allowed:
            _active_index_accesses += 1
    try:
        yield allowed
    finally:
        if allowed:
            with _INDEX_ACCESS_LOCK:
                _active_index_accesses -= 1


@contextmanager
def _reserve_seal(*, require_idle: bool = False):
    """Reserve exclusive index maintenance against ordinary readers/writers."""
    global _seal_reserved
    with _INDEX_ACCESS_LOCK, _SEAL_LOCK:
        reserved = _active_index_accesses == 0 and not _seal_reserved and not (
            require_idle and _SEAL["working"]
        )
        if reserved:
            _seal_reserved = True
    try:
        yield reserved
    finally:
        if reserved:
            with _INDEX_ACCESS_LOCK:
                _seal_reserved = False
# index.html needs one inline boot script (the wallpaper must be set before the
# first paint). Its hash is the only script allowed inline; everything else must
# come from the same origin. Inline styles stay allowed: the UI sets CSS custom
# properties and positions OCR boxes through style attributes.
def _inline_script_hashes() -> str:
    """Allow exactly the inline scripts shipped in index.html.

    The hash must be taken from the bytes we serve: a checkout with
    core.autocrlf=true stores the HTML as CRLF, while a LF checkout stores the
    same script with LF. A single pinned hash therefore blocks the theme
    script on half of the supported installations. Hashing both forms of the
    shipped script keeps CSP strict without depending on git settings.
    """
    hashes: set[str] = set()
    try:
        body = (WEB_DIR / "index.html").read_bytes()
        for script in re.findall(rb"<script>(.*?)</script>", body, re.S):
            for variant in (script, script.replace(b"\r\n", b"\n")):
                hashes.add(base64.b64encode(hashlib.sha256(variant).digest()).decode())
    except OSError:
        pass
    if not hashes:  # file missing: keep the two known-good hashes as fallback
        hashes = {
            "EBAKEmcFyIZ+Zr0CjGibsJ5/CpYnCYUUm2GSRQQe1Js=",  # LF
            "hV8nSnunfNCW8o8ir1tin5HSPAr1YF3byNiEs72cuPU=",  # CRLF
        }
    return " ".join(f"'sha256-{digest}'" for digest in sorted(hashes))


CSP = (
    "default-src 'self'; "
    f"script-src 'self' {_inline_script_hashes()}; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; font-src 'self' data:; "
    "connect-src 'self'; object-src 'none'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'"
)
# A wallpaper data URL is ~1.4x the decoded size; 32 MB still bounds a hostile
# body while leaving the 12 MB image cap enforced by the handler itself.
MAX_POST_BYTES = 32 * 1024 * 1024
REJECT_DRAIN_BYTES = 8 * 1024
REJECT_DRAIN_SECONDS = 0.1
WAL_CHECKPOINT_INTERVAL_S = 300  # a passive checkpoint every five minutes bounds WAL growth
KIND_MAP = {
    "docs": ("text", "code", "pdf", "docx", "pptx", "xlsx", "epub", "odt", "rtf"),
    "text": ("text",),
    "code": ("code",),
    "pdf": ("pdf",),
    "docx": ("docx",),
    "image": ("image",),
    "email": ("email",),
    "archive": ("archive",),
    "epub": ("epub",),
    "rtf": ("rtf",),
}

# Screenshots have no dedicated kind in the index: they are images whose name
# follows the patterns Windows and macOS produce (and the Russian localised
# ones). Matched case-insensitively on the basename, in Python - SQLite's
# lower() and LIKE are ASCII-only, so 'Снимок' would never match 'снимок'.
SCREENSHOT_FRAGMENTS = ("screenshot", "screen shot", "snip", "\u0441\u043d\u0438\u043c\u043e\u043a", "\u0441\u043a\u0440\u0438\u043d")
SCREENSHOT_MASKS = tuple(f"*{fragment}*" for fragment in SCREENSHOT_FRAGMENTS)


def _looks_like_screenshot(name: str) -> bool:
    base = name.replace("_", " ").lower()
    # These are literal substring globs; avoid five fnmatch dispatches
    # per image row when the recent-feed SQLite predicate scans a library.
    return any(fragment in base for fragment in SCREENSHOT_FRAGMENTS)


# A wallpaper is a picture, not a photo library: 12 MB covers a 4K JPEG and
# stops a 200 MB TIFF from being pasted into the window and into the config dir.
BACKGROUND_MAX = 12 * 1024 * 1024
BACKGROUND_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/avif": ".avif",
}
BACKGROUND_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif")


class IndexJob:
    """One indexing run at a time, with progress the UI can poll."""

    def __init__(self, cancel_check: Callable[[], bool] | None = None) -> None:
        self._shutdown_check = cancel_check
        self._cancel = threading.Event()
        self.job_id = ""
        self.lock = threading.Lock()
        self.running = False
        self.position = 0
        self.total = 0
        self.status = ""
        self.path = ""
        self.started_at = 0.0
        self.finished_at = 0.0
        self.result: dict | None = None
        self.error: str | None = None
        self.thread: threading.Thread | None = None

    def snapshot(self) -> dict:
        with self.lock:
            elapsed = (self.finished_at or time.monotonic()) - self.started_at if self.started_at else 0.0
            return {
                "running": self.running,
                "job_id": self.job_id,
                "cancel_requested": self._cancel.is_set(),
                "position": self.position,
                "total": self.total,
                "status": self.status,
                "path": self.path,
                "elapsed": round(elapsed, 1),
                "result": self.result,
                "error": self.error,
            }

    def request_cancel(self, job_id: str) -> bool:
        with self.lock:
            if not self.running or self.job_id != job_id or self.status == "finalize":
                return False
            self._cancel.set()
            return True

    def _should_cancel(self) -> bool:
        return self._cancel.is_set() or bool(self._shutdown_check and self._shutdown_check())

    def start(self, roots: list[str], config: IndexConfig, db_path: Path, prune: bool) -> bool:
        with self.lock:
            if self.running:
                return False
            self._cancel.clear()
            self.job_id = uuid.uuid4().hex
            self.running = True
            self.position = 0
            self.total = 0
            self.status = "starting"
            self.path = ""
            self.started_at = time.monotonic()
            self.finished_at = 0.0
            self.result = None
            self.error = None
            self.thread = threading.Thread(
                target=self._run, args=(list(roots), replace(config), db_path, prune), daemon=True
            )
            try:
                self.thread.start()
            except BaseException:
                self.thread = None
                self.running = False
                raise
            return True

    def _run(self, roots: list[str], config: IndexConfig, db_path: Path, prune: bool) -> None:
        from .indexer import IndexCancelled, run_index

        store = None
        try:
            embedder = get_embedder("auto", config.model_dir)
            visual = get_visual_embedder(config.model_dir)
            store = Store(db_path, embedder.name, embedder.dim)

            def progress(position: int, total: int, status: str, path: str) -> None:
                with self.lock:
                    # Accept a stop until finalization begins, but never interrupt
                    # the durable prune/backfill step in the middle.
                    if status == "finalize" and self._cancel.is_set():
                        raise IndexCancelled("indexing cancelled")
                    self.position = position
                    self.total = total
                    self.status = status
                    self.path = path

            stats = run_index(
                roots, config, store, embedder, visual, prune=prune, progress=progress,
                # Started from the window, so the window keeps its cores: the
                # extractors run below normal and the pool leaves headroom.
                # `autofind index` from a terminal stays at full speed.
                interactive=True, cancel_check=self._should_cancel,
            )
            with self.lock:
                self.result = stats.as_dict()
            STATE.log.write(
                f"index finished in {stats.seconds:.1f}s: "
                f"{stats.indexed} indexed, {stats.skipped} skipped, {stats.pruned} pruned"
            )
        except IndexCancelled:
            with self.lock:
                self.status = "cancelled"
            STATE.log.write("index stopped at the last committed checkpoint")
        except Exception as exc:
            with self.lock:
                self.error = f"{type(exc).__name__}: {exc}"
            STATE.log.write(f"index failed: {self.error}", level="error")
        finally:
            try:
                if store is not None:
                    store.close()
            finally:
                clear_search_cache()
                with self.lock:
                    # Do not release the active slot until every terminal
                    # field belongs to this job, not its possible successor.
                    self.finished_at = time.monotonic()
                    self.running = False



# Duplicate reports are expensive to recompute (the document fingerprint reads
# the head of up to 4 000 files) and stay valid until the index file changes.
# The key includes the Store's file stamps, so an index run or a delete makes
# the entry unreachable and the next request scans again.
DUP_CACHE_SIZE = 16

# Identical queries are common while a user refines a search (typing, paging,
# window reopen). The ranking is deterministic for a given query and index
# generation, so keep the rendered payload briefly. Every write and eviction
# clears it, so a pin/tag/index change is visible on the next request.
# The cache holds the serialized JSON bytes, not dicts: a cached hit skips
# re-serialization, and the byte total — snippets are the fat part — is what
# actually bounds RSS. 48 entries alone meant up to ~15 MB of rendered text,
# but it also evicted a query after 48 *distinct* later queries, turning a
# 0.43 ms repeat into a 391 ms cold search. The byte cap still bounds RSS;
# the larger count keeps a short refinement session alive.
SEARCH_CACHE_LIMIT = 256
SEARCH_CACHE_MAX_BYTES = 4 * 1024 * 1024


def clear_search_cache() -> None:
    """Single place that drops the query cache on writes and eviction.

    `prune_search_cache` iterates the same dict under STATE.search_lock, so a bare
    clear() from a write thread can raise "dictionary changed size during
    iteration" in a concurrent search.
    """
    with STATE.search_lock:
        STATE.search_cache.clear()
        STATE.search_cache_bytes = 0
        STATE.search_revision += 1


def _response_cache_stamp(store: Store) -> tuple | None:
    """A cache entry belongs to a verified committed read connection generation.

    A verified optional result-generation clock shares cache entries across
    pooled readers without invalidating them on history-only writes. Legacy
    or unverified databases fall back to connection-local data_version.
    Sealed/locked indexes never share rendered plaintext responses. The BM25
    publication token also distinguishes a cold FTS5 ranker from the warm
    in-memory ranker, independent of SQLite's content generation.
    """
    from .packed_content import identity

    if not store.readonly or store.conn.in_transaction or vault_mod.current() is not None:
        return None
    try:
        ranker = bm25_response_token()
        if ranker is None:
            return None
        file_id = identity(store.path)
        if file_id is None or file_id != store._packed_file_identity:
            return None
        result_generation = getattr(store, "generation_token", None)
        verified = result_generation("result") if result_generation is not None else None
        before = store.conn.execute("PRAGMA data_version").fetchone()[0]
        sealed = store.conn.execute("SELECT value FROM meta WHERE key='sealed'").fetchone()
        if sealed is not None and sealed[0] != "0":
            return None
        if verified is not None and result_generation is not None:
            if (result_generation("result") != verified or identity(store.path) != file_id
                    or vault_mod.current() is not None or store.conn.in_transaction
                    or bm25_response_token() != ranker):
                return None
            return ("result-clock", file_id, verified, ranker)
        after = store.conn.execute("PRAGMA data_version").fetchone()[0]
        if (before != after or identity(store.path) != file_id
                or vault_mod.current() is not None or bm25_response_token() != ranker):
            return None
        nonce = store._response_cache_nonce
        if nonce is None:
            nonce = uuid.uuid4().hex
            store._response_cache_nonce = nonce
        return (file_id, nonce, after, ranker)
    except (sqlite3.Error, OSError):
        return None


def _response_cache_key(query_key: str, stamp: tuple | None) -> str | None:
    return None if stamp is None else repr(stamp) + "\x1f" + query_key


def _cache_may_contain_query(query_key: str) -> bool:
    """Caller holds search_lock; no generation probe on a certain miss."""
    suffix = "\x1f" + query_key
    # Both cache count and total bytes are already bounded. A suffix match
    # is only a possibility, never authority to serve a response: the exact
    # current-generation key is still checked below.
    return any(key.endswith(suffix) for key in STATE.search_cache)


def prune_search_cache(cache: dict[str, bytes] | None = None) -> None:
    """Evict oldest entries until count and serialized-byte budgets both fit.

    Caller holds `STATE.search_lock`. Values are JSON bytes: unpacking them as
    ``_, evicted = ...`` raised "too many values to unpack" at the first
    eviction, turning every later search into HTTP 500.
    """
    cache = STATE.search_cache if cache is None else cache
    total = sum(len(value) for value in cache.values())
    while len(cache) >= SEARCH_CACHE_LIMIT or total > SEARCH_CACHE_MAX_BYTES:
        if not cache:
            break
        total -= len(cache.pop(next(iter(cache))))


class _ReadStores:
    """Reuse read-only Stores across requests.

    `ThreadingHTTPServer` gives every request its own thread, and a fresh
    read-only Store measured 0.9 ms — a connection plus a 1 GB mmap window that
    is unmapped again on close. A Store is lent to one request at a time, and
    in WAL mode a connection sees every committed write, so holding it is safe:
    `VectorCache` and the name index key themselves on the file stamps, and an
    indexer run is visible on the next SELECT. Four connections is plenty for
    one desktop; further callers wait for a loan instead of opening another.
    """

    def __init__(self, limit: int = 4) -> None:
        self._cond = threading.Condition()
        self._free: list[Store] = []
        self._in_use = 0
        self._limit = max(1, limit)
        self._generation = 0
        self._leases: dict[int, int] = {}
        self._shutdown = False

    def acquire(self, factory) -> Store:
        """Lend at most `_limit` Stores; extra callers wait for a release.

        The old version popped from `_free` or called `factory()` unconditionally,
        so 100 concurrent searches opened 100 connections/mmaps despite the
        "Four connections is plenty" comment. The budget counts live loans,
        whether the Store came from the pool or was just created.
        """
        with self._cond:
            while self._in_use >= self._limit and not self._shutdown:
                self._cond.wait()
            if self._shutdown:
                raise RuntimeError("read-store pool is shut down")
            if self._free:
                store = self._free.pop()
            else:
                # Created under the lock so a failed factory cannot hand out a
                # permit or push the live count past the limit.
                store = factory()
            self._in_use += 1
            self._leases[id(store)] = self._generation
            return store

    def release(self, store: Store) -> None:
        with self._cond:
            generation = self._leases.pop(id(store), None)
            if generation is not None:
                self._in_use -= 1
            keep = (
                generation == self._generation
                and not self._shutdown
                and len(self._free) < self._limit
            )
            if keep:
                self._free.append(store)
            self._cond.notify_all()
        if not keep:
            store.close()

    def close_all(self) -> None:
        with self._cond:
            self._generation += 1
            stores, self._free = self._free, []
        for store in stores:
            store.close()

    def shutdown(self) -> None:
        """Stop lending Stores and close active leases when they return."""
        with self._cond:
            self._shutdown = True
            self._generation += 1
            stores, self._free = self._free, []
            self._cond.notify_all()
        for store in stores:
            store.close()

    def reopen(self) -> None:
        """Allow a new server lifecycle; older outstanding leases stay stale."""
        with self._cond:
            self._shutdown = False
            self._generation += 1
            stores, self._free = self._free, []
            self._cond.notify_all()
        for store in stores:
            store.close()


# RAM soft limit (configurable via AUTOFIND_RAM_LIMIT_MB): when private memory
# crosses it, rebuildable caches are dropped between requests. See
# core.memguard — soft, cooldown-guarded, never touching a running job.

# Server event log: index runs, watcher errors, boot. Written into the config
# home so it travels with the index; rotated by size (core.logger).




def close_write_store() -> None:
    """Drop the shared writable Store (eviction, shutdown, index swap)."""
    with STATE.write_store_lock:
        if STATE.write_store is not None:
            try:
                STATE.write_store.close()
            except Exception:
                pass
            STATE.write_store = None


def shutdown_read_stores() -> None:
    """Stop read-store loans and close borrowed connections as requests finish."""
    STATE.read_stores.shutdown()


def evict_caches(reason: str) -> None:
    """Drop every rebuildable cache. Costs seconds on the next query, frees MB now."""
    STATE.cache.clear()
    NAME_CACHE.clear()
    clear_search_cache()
    clear_text_caches()
    with STATE.dup_lock:
        STATE.dup_cache.clear()
    STATE.read_stores.close_all()
    close_write_store()
    if reason in ("seal", "privacy purge"):
        # No index request can borrow these during exclusive maintenance.
        with MCP_LOCK:
            if STATE.mcp is not None:
                STATE.mcp.close()
        if STATE.reader is not None:
            STATE.reader.close()
            STATE.reader = None
    STATE.soft_limit.mark_evicted(reason)


def _json_text(value) -> str:
    """OCR text as JSON-safe str: rows written by older builds hold BLOBs,
    which would kill json.dumps with "Object of type bytes is not JSON
    serializable" the moment a screenshot preview opened."""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return str(value)


def _csv_cell(value) -> str:
    """Prefix spreadsheet formula markers in text that came from disk names."""
    text = str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _intersect_kind_choice(parsed: ParsedQuery, kinds: tuple[str, ...]) -> None:
    """A selected UI category further narrows OR-ed explicit type terms."""
    selected = set(kinds)
    if not parsed.kinds:
        parsed.kinds = selected
        return
    overlap = parsed.kinds & selected
    if overlap:
        parsed.kinds = overlap
    else:
        # Empty kinds means unconstrained to the retrieval paths. Preserve the
        # nonempty explicit set and exclude all of it to represent a contradiction.
        parsed.not_kinds |= parsed.kinds


def _intersect_since(window: Range | None, since_ts: float) -> Range:
    """The calendar's lower bound narrows any explicit modified window."""
    if window is None:
        return Range(since_ts, None)
    low = since_ts if window.low is None else max(window.low, since_ts)
    return Range(low, window.high)


def _int_param(query: dict, name: str, default: int, lo: int | None = None,
               hi: int | None = None) -> int:
    """One query value as int; bad input falls back instead of raising 500.

    SQLite treats LIMIT -1 as "no limit", so clients must never be able to
    smuggle a negative value into a page size through `?limit=-1`.
    """
    try:
        value = int((query.get(name) or [str(default)])[0])
    except (TypeError, ValueError, IndexError):
        return default
    if lo is not None:
        value = max(lo, value)
    if hi is not None:
        value = min(hi, value)
    return value


TAIL_MAX_LINE_CHARS = 4096


def _tail_lines(path: Path, lines: int, max_bytes: int = 256 * 1024) -> list[str]:
    """Last `lines` of a text file, reading at most `max_bytes` from the end.

    `Logger.tail` calls readlines() on the whole file — harmless for a 2 MB
    rotated log, but an unbounded read if someone pointed the home at a huge
    file. Seeking from EOF keeps the viewer bounded no matter what landed there.
    A partial first line is discarded so the tail never starts mid-character.
    """
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - max_bytes)
            handle.seek(start)
            chunk = handle.read(size - start)
    except OSError:
        return []
    text = chunk.decode("utf-8", "replace")
    parts = text.splitlines()
    if start and len(parts) > 1:
        parts = parts[1:]
    if lines <= 0:
        return []
    # A log line with no newline for hundreds of KB would otherwise return one
    # enormous string. Keep the tail of that line, not the whole blob.
    return [
        line[-TAIL_MAX_LINE_CHARS:] if len(line) > TAIL_MAX_LINE_CHARS else line
        for line in parts[-lines:]
    ]


def _table_count(store, table: str) -> int:
    """True COUNT(*) for an audit table, zero when an older index lacks it."""
    try:
        return int(store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    except sqlite3.Error:
        return 0




def _ensure_vault(config) -> None:
    """Load the vault key once per process when it can be done silently.

    A long-running window started before the key existed (or before sealing)
    would answer every sealed-blob read with VaultError. DPAPI keys unwrap
    without a human, so a silent retry at the first store request fixes that;
    passphrase keys are left for `try_autoload`'s env-var path, and a request
    that still needs one fails with the normal seal-status instructions.
    """
    if STATE.vault_tried or vault_mod.current() is not None:
        return
    STATE.vault_tried = True
    if not vault_mod.is_enabled(config.home):
        return
    if vault_mod.key_mode(config.home) == "passphrase":
        return
    try:
        vault_mod.load(config.home)
    except vault_mod.VaultError:
        pass


def _maybe_evict() -> None:
    """Called between requests; eviction is skipped while a job is running."""
    with _SEAL_LOCK:
        if _SEAL["working"]:
            return
    if not STATE.soft_limit.exceeded() or STATE.job.running:
        return
    with _index_access() as allowed:
        if allowed:
            try:
                evict_caches(f"rss over {STATE.soft_limit.limit_mb:.0f} MB")
            except Exception:
                pass  # a failed eviction must not fail the request that follows
# What the boot screen polls. The server answers requests from the first
# millisecond. Normally "ready" follows speculative vector warm-up. For a
# qualified hidden start, it means startup checks completed; the separate
# rank_cache_warmup field tells the truth about deferred rank caches.
SERVER_STARTED = time.time()

# Set by serve(): the MCP handler keeps a warm Store between tool calls, and the
# token is read once at startup rather than per request.
# Per-boot CSRF token for the browser UI. The page is served by this same
# origin and carries the value in a <meta> tag; script on another origin
# cannot read it (same-origin policy) and cannot set a request header
# (no-cors), so a hostile page cannot reach /api/* even if a browser does
# not send Sec-Fetch-* headers. Regenerated on every start, never on disk.
# The resident read-only Store kept open by `_prewarm`; see there for why.
# All mutable server state in one place. Constants above are not state and
# stay module-level; the fields here are reset by `start_server` and exposed
# to tests as `api.STATE`.
def _new_state(home: Path, lifetime: ServerLifetime | None = None) -> AppState:
    return AppState(
        job=IndexJob(lifetime.stop.is_set if lifetime is not None else None),
        job_lock=threading.Lock(),
        watcher=None,
        watch_lock=threading.Lock(),
        cache=VectorCache(),
        read_stores=_ReadStores(),
        soft_limit=SoftLimit(),
        log=Logger(home / "autofind.log"),
        ready={
            "ready": False,
            "stage": "boot",
            "warm_ms": None,
            "at": None,
            "error": None,
            "started": time.time(),
        },
        mcp=None,
        mcp_token="",
        session_token="",
        reader=None,
        vault_tried=False,
        write_store=None,
        write_store_lock=threading.Lock(),
        dup_lock=threading.Lock(),
        search_lock=threading.Lock(),
        dup_cache={},
        search_cache={},
        search_cache_bytes=0,
    )


STATE = _new_state(default_home())

# Routes that answer before any token check. `/api/health` is a liveness
# probe with no index data; everything else needs the token once the caller
# looks like a browser.
TOKEN_EXEMPT_ROUTES = frozenset({"/api/health", "/mcp"})
# Paths with explicit 405/Allow handling for accidental GET requests.
# They are not read operations, so omit them from the documented GET routes.
POST_ONLY_ROUTES = frozenset({"/api/open", "/api/reveal", "/api/index/cancel"})

# One table per verb is the source of truth for dispatch. Each entry is
# (Handler method, argument kind): `query` = parse_qs dict, `payload` = decoded
# JSON body, `none` = call with no argument. A route's whole policy lives in
# one line here instead of a 150-line if/elif chain where an alias can be
# added twice or not at all. openapi.ROUTES describes the same set for clients.
GET_ROUTES: dict[str, tuple[str, str]] = {
    "/api/search": ("_search", "query"),
    "/api/stats": ("_stats", "none"),
    "/api/status": ("_status", "none"),
    "/api/progress": ("_progress", "none"),
    "/api/ready": ("_ready", "none"),
    "/api/ocr": ("_ocr_report", "none"),
    "/api/log": ("_log", "query"),
    "/api/onboarding": ("_onboarding", "none"),
    "/api/import/kensaku": ("_kensaku_scan", "none"),
    "/api/compare/kensaku/status": ("_kensaku_compare_status", "none"),
    "/api/compare/kensaku/search": ("_kensaku_compare_search", "query"),
    "/api/compare/autofind/search": ("_autofind_compare_search", "query"),
    "/api/thumb": ("_thumb", "query"),
    "/api/ocr-boxes": ("_ocr_boxes", "query"),
    "/api/preview": ("_preview", "query"),
    "/api/similar": ("_similar", "query"),
    "/api/images": ("_images", "query"),
    "/api/watch": ("_watch_get", "none"),
    "/api/privacy": ("_privacy", "none"),
    "/api/screen": ("_screen", "query"),
    "/api/seal": ("_seal_status", "none"),
    "/api/self-test": ("_self_test", "none"),
    "/api/health": ("_health", "none"),
    "/api/personal": ("_personal", "none"),
    "/api/background": ("_background", "none"),
    "/api/pins": ("_pins_get", "none"),
    "/api/saved": ("_saved_get", "none"),
    "/api/aliases": ("_aliases_get", "none"),
    "/api/types": ("_types", "none"),
    "/api/tags": ("_tags", "none"),
    "/api/notes": ("_notes", "query"),
    "/api/tag-colors": ("_tag_colors", "none"),
    "/api/collections": ("_collections", "none"),
    "/api/hotkeys": ("_hotkeys", "none"),
    "/api/audit": ("_audit", "none"),
    "/api/openapi.json": ("_openapi", "none"),
    "/api/export": ("_export", "query"),
    "/api/symbols": ("_symbols", "query"),
    "/api/duplicates": ("_duplicates", "query"),
    "/api/duplicates/stream": ("_duplicates_stream", "query"),
    "/api/vault": ("_vault_status", "none"),
    "/api/vault/status": ("_vault_status", "none"),
    "/api/autostart": ("_autostart_get", "none"),
    "/api/rules": ("_rules_get", "none"),
    "/api/index-rules": ("_rules_get", "none"),
    "/api/backup": ("_backup_status", "none"),
    "/api/backup/status": ("_backup_status", "none"),
    "/api/portable": ("_portable_get", "none"),
    "/api/similar-files": ("_similar_files", "query"),
    "/api/history": ("_history", "query"),
    "/api/query-history": ("_history", "query"),
    "/api/recent": ("_recent", "query"),
    "/api/exclusions": ("_exclusions", "none"),
    "/api/ignore": ("_exclusions", "none"),
    "/api/privacy/categories": ("_privacy_categories", "none"),
    # Never perform these side effects on GET.
    "/api/index/cancel": ("_post_only", "none"),
    "/api/open": ("_post_only", "none"),
    "/api/reveal": ("_post_only", "none"),
}

POST_ROUTES: dict[str, tuple[str, str]] = {
    "/api/open": ("_post_open", "payload"),
    "/api/reveal": ("_post_reveal", "payload"),
    "/api/index": ("_post_index", "payload"),
    "/api/index/cancel": ("_cancel_index", "payload"),
    "/api/screen": ("_post_screen", "payload"),
    "/mcp": ("_mcp", "payload"),
    "/api/reindex": ("_reindex", "none"),
    "/api/watch": ("_watch", "payload"),
    "/api/delete": ("_delete_files", "payload"),
    "/api/privacy": ("_set_privacy", "payload"),
    "/api/seal": ("_set_seal", "payload"),
    "/api/privacy/purge": ("_purge", "none"),
    "/api/pin": ("_pin", "payload"),
    "/api/saved": ("_save_search", "payload"),
    "/api/saved/drop": ("_drop_search", "payload"),
    "/api/alias": ("_set_alias", "payload"),
    "/api/alias/drop": ("_drop_alias", "payload"),
    "/api/types": ("_set_types", "payload"),
    "/api/tag": ("_set_tags", "payload"),
    "/api/reindex-one": ("_reindex_one", "payload"),
    "/api/screenshot": ("_index_screenshot", "payload"),
    "/api/note": ("_set_note", "payload"),
    "/api/tag-color": ("_set_tag_color", "payload"),
    "/api/collections": ("_set_collections", "payload"),
    "/api/hotkeys": ("_set_hotkeys", "payload"),
    "/api/background": ("_set_background", "payload"),
    "/api/onboarding/done": ("_onboarding_done", "none"),
    "/api/onboarding/reset": ("_onboarding_reset", "none"),
    "/api/autostart": ("_autostart", "payload"),
    "/api/import/kensaku": ("_kensaku_import", "none"),
    "/api/compare/kensaku/start": ("_kensaku_compare_start", "none"),
    "/api/compare/kensaku/stop": ("_kensaku_compare_stop", "none"),
    "/api/focus": ("_post_focus", "none"),
    "/api/vault": ("_set_vault", "payload"),
    "/api/vault/passphrase": ("_set_vault", "payload"),
    "/api/rules": ("_set_rules", "payload"),
    "/api/index-rules": ("_set_rules", "payload"),
    "/api/backup": ("_run_backup", "payload"),
    "/api/exclusions": ("_set_exclusions", "payload"),
    "/api/ignore": ("_set_exclusions", "payload"),
    "/api/reindex-folder": ("_reindex_folder", "payload"),
    "/api/reindex/folder": ("_reindex_folder", "payload"),
    "/api/privacy/categories": ("_set_privacy_categories", "payload"),
    "/api/note/drop": ("_drop_note", "payload"),
}


def _new_session_token() -> str:
    return secrets.token_urlsafe(24)


def _inject_session_token(body: bytes) -> bytes:
    """Put the per-boot token into the page's <head> without editing the file.

    The UI reads it once (`afToken()` in app.js) and sends it on every /api
    call; a page on another origin cannot read this document at all.
    """
    if not STATE.session_token:
        return body
    at = body.find(b"<head>")
    if at < 0:
        return body
    at += len(b"<head>")
    tag = f'<meta name="af-token" content="{STATE.session_token}">'.encode("ascii")
    return body[:at] + tag + body[at:]


def _thumb_url(file_id: int) -> str:
    """Thumbnail URL with the token in the query.

    `<img src>` cannot set a header, and a query string is the only channel a
    same-origin image request has. The value is per-boot and the response is
    `no-store`, so it never lands in a cache another origin can read.
    """
    suffix = f"&t={STATE.session_token}" if STATE.session_token else ""
    return f"/api/thumb?id={file_id}{suffix}"


def _mcp_token_ok(header: str | None) -> bool:
    """Constant-time bearer check against the token on disk."""
    expected = STATE.mcp_token
    if not expected or not header:
        return False
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value:
        return False
    return value.strip().isascii() and secrets.compare_digest(value.strip(), expected)


def _trash_path(path: Path) -> None:
    """Move a file to the recycle bin on Windows; unlink it elsewhere.

    A screenshot you delete by mistake is still recoverable where the OS has a
    recycle bin, which is the whole point of putting a bin icon on the button.
    """
    if not stat.S_ISREG(path.lstat().st_mode):
        raise OSError("refusing to trash a non-regular file")
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class _SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [
                ("hwnd", wintypes.HWND),
                ("wFunc", wintypes.UINT),
                ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR),
                ("fFlags", ctypes.c_uint16),
                ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", wintypes.LPCWSTR),
            ]

        op = _SHFILEOPSTRUCTW()
        op.wFunc = 3  # FO_DELETE
        op.pFrom = str(path) + "\0\0"
        op.fFlags = 0x40 | 0x10 | 0x4 | 0x400  # ALLOWUNDO, no prompts
        result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if result != 0:
            raise OSError(f"cannot move to the recycle bin: {result}")
        if op.fAnyOperationsAborted:
            raise OSError("recycle bin operation was aborted")
        return
    path.unlink()


# In-RAM BM25 for the long-lived server: a multi-word query costs a few ms of
# numpy gathers instead of ~100 ms of FTS5 prefix expansion. The old 200k-chunk
# RAM gate is moot since the build lands in a fingerprinted mmap sidecar — any
# size pays one build, then serves file-backed postings with no private-memory
# cost — so the server always allows it (`Store.inram_bm25` still consults
# AUTOFIND_RAM_BM25=0 for a global opt-out).


def store_sealed(db_path) -> bool:
    """Paranoid mode on this index: meta flag `sealed`."""
    from .vault_service import store_sealed as read_sealed

    return read_sealed(db_path)


def _window_handles() -> set[int] | None:
    """Every top-level window on screen right now, or None if it cannot be read."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        handles: set[int] = set()

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def collect(hwnd, _):
            handles.add(int(hwnd))
            return True

        ctypes.windll.user32.EnumWindows(collect, 0)
        return handles
    except Exception:
        return None


def _activate_window(hwnd: int) -> None:
    """Put `hwnd` in front, including past Windows' foreground lock."""
    import ctypes

    user32 = ctypes.windll.user32
    user32.AllowSetForegroundWindow(-1)  # ASFW_ANY, honoured if we own the foreground
    user32.ShowWindow(hwnd, 9)           # SW_RESTORE
    if int(user32.GetForegroundWindow()) == hwnd:
        return
    # While another process owns the foreground, SetForegroundWindow is refused.
    # A synthetic Alt keypress marks us as "user input", which is the documented
    # condition under which Windows lets the call through.
    VK_MENU, KEYEVENTF_KEYUP = 0x12, 0x0002
    user32.keybd_event(VK_MENU, 0, 0, 0)
    try:
        user32.SetForegroundWindow(hwnd)
    finally:
        user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    if int(user32.GetForegroundWindow()) == hwnd:
        return
    # Last resort: share the foreground thread's input queue and try again.
    foreground = user32.GetForegroundWindow()
    fg_thread = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
    current = ctypes.windll.kernel32.GetCurrentThreadId()
    if fg_thread and fg_thread != current:
        user32.AttachThreadInput(current, fg_thread, True)
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            user32.AttachThreadInput(current, fg_thread, False)


def _raise_opened_window(
    before: set[int], needles: tuple[str, ...], timeout: float = 3.0
) -> None:
    """Bring the window that an external open just created to the front.

    Windows hands the foreground to the process that was already active (the
    browser), so `startfile` and `explorer /select` routinely open *behind* it
    and the person has to alt-tab to see what they asked for. A new top-level
    handle is the reliable signal; a viewer that reuses its window is matched
    by the document or folder name in the title after a short grace period.
    """
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return
    user32 = ctypes.windll.user32
    own = os.getpid()
    needles = tuple(n.lower() for n in needles if len(n) >= 3)
    started = time.time()
    while time.time() - started < timeout:
        fresh = 0
        named = 0

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def scan(hwnd, _):
            nonlocal fresh, named
            handle = int(hwnd)
            if not user32.IsWindowVisible(hwnd):
                return True
            # Popups, tooltips and IME hosts are top-level enough to appear in
            # EnumWindows while a window is being built; only a root owner that
            # can actually take focus is the window the person meant.
            if int(user32.GetAncestor(hwnd, 2)) != handle:  # GA_ROOT
                return True
            style = user32.GetWindowLongW(hwnd, -20) & 0xFFFFFFFF  # GWL_EXSTYLE
            if style & (0x00000080 | 0x08000000):  # TOOLWINDOW | NOACTIVATE
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) == own:
                return True
            if handle not in before:
                fresh = handle
                return False
            if not needles:
                return True
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            title = buffer.value.lower()
            if any(needle in title for needle in needles):
                named = handle
                return False
            return True

        user32.EnumWindows(scan, 0)
        target = named or fresh
        if target and (fresh or time.time() - started > 1.2):
            _activate_window(target)
            return
        time.sleep(0.08)


def _owned_request(method):
    @wraps(method)
    def dispatch(self, *args, **kwargs):
        lifetime = getattr(getattr(self, "server", None), "lifetime", None)
        if lifetime is None:  # standalone handler unit tests
            return method(self, *args, **kwargs)
        with lifetime.request() as admitted:
            if not admitted:
                self._replied = False
                self.close_connection = True
                self._error("server is stopping", 503)
                return None
            return method(self, *args, **kwargs)
    return dispatch


class Handler(BaseHTTPRequestHandler):
    # One version everywhere (health/status/openapi read the same constant).
    server_version = f"AutoFind/{_APP_VERSION}"
    # Keep-alive: without it every keystroke reopens a loopback connection,
    # which intermittently costs ~15 ms on Windows and wrecks p95 even when
    # the cached search itself takes under a millisecond.
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    config: IndexConfig
    db_path: Path
    # Set by the desktop app so a second launch can raise the existing window
    # instead of starting a rival instance. None in plain browser mode.
    focus_hook = None

    # ------------------------------------------------------------- plumbing

    def log_message(self, fmt: str, *args) -> None:  # quieter console
        if os.environ.get("AUTOFIND_VERBOSE"):
            super().log_message(fmt, *args)

    def _host_ok(self) -> bool:
        # urlparse handles [::1]:port; a plain split(":")[0] turned that into
        # "[" and rejected the IPv6 loopback the allow-list lists explicitly.
        raw_host = (self.headers.get("Host") or "").strip()
        try:
            parsed_host = urlparse(f"//{raw_host}")
            host = parsed_host.hostname or ""
            host_port = parsed_host.port
        except ValueError:  # malformed "host:port" or bracketed host
            return False
        if host not in ALLOWED_HOSTS or parsed_host.username is not None or parsed_host.path or parsed_host.query or parsed_host.fragment:
            return False
        # A Host pointing at a different port is DNS rebinding even when the
        # hostname is loopback: the browser can reach a server we did not bind.
        server = getattr(self, "server", None)
        if server is not None and host_port is not None:
            if host_port != server.server_address[1]:
                return False
        # A browser sends Origin on every cross-site request - including the
        # text/plain form posts a hostile page can aim at these endpoints.
        # Comparing only the hostname let http://localhost:8080 impersonate a
        # server on 8765, so the full http://Host (scheme + port) must match.
        origin = self.headers.get("Origin")
        if origin:
            try:
                parsed_origin = urlparse(origin)
            except ValueError:
                return False
            expected = f"http://{raw_host}"
            if origin.rstrip("/") != expected and (
                parsed_origin.scheme != "http"
                or parsed_origin.netloc.lower() != raw_host.lower()
            ):
                return False
        return True

    # ------------------------------------------------------- request origin

    def _cross_site(self) -> bool:
        """True when the browser itself labels this request cross-site.

        `Sec-Fetch-Site` is a forbidden header: page script cannot set it, so
        its value is the browser's own verdict about who initiated the
        request. `same-origin` and `none` (typed URL, bookmark) are the only
        values that can come from our own UI; `cross-site`, `same-site` and
        `none`-less strangers are refused for every /api route.
        """
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        return bool(site) and site not in ("same-origin", "none")

    def _browser_request(self) -> bool:
        """A browser is on the other end, judged by headers it always sends.

        Scripts and MCP clients (curl, urllib, the desktop shell's own fetch
        wrapper before it gained a token) send none of these. A local process
        that fakes the absence is not a new threat: it can read the index
        file directly, which no HTTP token can prevent.
        """
        return any(
            self.headers.get(name) is not None
            for name in ("Sec-Fetch-Site", "Sec-Fetch-Mode", "Sec-Fetch-Dest", "Origin")
        )

    def _token_ok(self) -> bool:
        """Per-boot CSRF token, from a header or (for <img>) the query string."""
        supplied = (self.headers.get("X-AutoFind-Token") or "").strip()
        if not supplied:
            supplied = (parse_qs(urlparse(self.path).query).get("t") or [""])[0]
        if not STATE.session_token or not supplied:
            return False
        return supplied.isascii() and hmac.compare_digest(supplied, STATE.session_token)

    def _api_gate(self, route: str, *, unread_post: bool = False) -> bool:
        """One gate for every /api and /mcp request. True means "carry on"."""
        reject = self._reject_unread_post if unread_post else self._error
        if self._cross_site():
            reject("cross-site request refused", 403)
            return False
        if route in TOKEN_EXEMPT_ROUTES:
            return True
        if self._browser_request() and not self._token_ok():
            reject("missing or stale session token — reload the page", 403)
            return False
        return True

    def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8",
              extra_headers: dict[str, str] | None = None) -> None:
        # Marks the response as sent so a late exception cannot start a second
        # response on the same keep-alive connection.
        self._replied = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, payload, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
        # Compact separators: the search payload is tens of KB of JSON and
        # the browser never re-formats it anyway.
        self._send(status, json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                   extra_headers=extra_headers)

    def _error(self, message: str, status: int = 400) -> None:
        self._json({"error": message}, status)

    def _store(self, readonly: bool = True) -> Store:
        _ensure_vault(self.config)
        embedder = get_embedder("auto", self.config.model_dir)
        return Store(self.db_path, embedder.name, embedder.dim, readonly=readonly, cache=STATE.cache,
                     vector_backend=self.config.vector_backend, ram_bm25=True)

    # ------------------------------------------------------------------ GET

    @_owned_request
    def do_GET(self) -> None:
        _maybe_evict()
        # One handler instance serves several keep-alive requests; reset the
        # "response sent" flag so the error path cannot double-send.
        self._replied = False
        if not self._host_ok():
            self._error("bad host", 403)
            return
        try:
            parsed = urlparse(self.path)
        except ValueError:
            self._error("invalid request target")
            return
        route = parsed.path
        query = parse_qs(parsed.query)

        try:
            if route == "/mcp":
                # The STATE.mcp transport is POST-only; a GET here is usually a client
                # probing for the legacy SSE endpoint. RFC 9110 requires Allow
                # on a 405 so clients can discover the real verb.
                self._json({
                    "error": "use POST for JSON-RPC",
                    "transport": "streamable-http",
                    "endpoint": "/mcp",
                }, 405, {"Allow": "POST"})
            elif route.startswith("/api/"):
                if not self._api_gate(route):
                    return
                self._api_get(route, query)
            else:
                self._static(route)
        except Exception as exc:
            STATE.log.write(f"GET {self.path} failed: {type(exc).__name__}: {exc}", level="error")
            if not self._replied:
                self._error(f"{type(exc).__name__}: {exc}", 500)

    def _api_get(self, route: str, query: dict) -> None:
        """Table dispatch. Unknown paths and aliases live in GET_ROUTES only."""
        entry = GET_ROUTES.get(route)
        if entry is None:
            self._error("unknown route", 404)
            return
        method, argument = entry
        handler = getattr(self, method)
        def dispatch():
            if argument == "query":
                handler(query)
            else:
                handler()
        if method == "_screen":
            with SCREEN_MEMORY_LOCK:
                dispatch()
        elif method in {"_health", "_progress", "_ready", "_seal_status", "_vault_status",
                        "_watch_get", "_background", "_openapi", "_post_only", "_log",
                        "_autostart_get", "_rules_get", "_portable_get", "_onboarding"}:
            # Progress and maintenance screens stay available while the index is sealed.
            dispatch()
        else:
            with _index_access() as allowed:
                if not allowed:
                    self._error("index encryption is changing; retry when it finishes", 409)
                    return
                dispatch()

    # ------------------------------------------------------- GET adapters

    def _post_only(self) -> None:
        self._json({"error": "use POST"}, 405, {"Allow": "POST"})

    def _progress(self) -> None:
        self._json(STATE.job.snapshot())

    def _ready(self) -> None:
        payload = {
            **STATE.ready,
            "uptime_ms": round((time.time() - STATE.ready["started"]) * 1000.0, 1),
        }
        if STATE.deferred_warm is not None:
            payload["rank_cache_warmup"] = STATE.deferred_warm.status
        self._json(payload)

    def _ocr_report(self) -> None:
        from .ocr import engine_report

        self._json(engine_report(self.config.ocr_languages))

    def _log(self, query: dict) -> None:
        lines = _int_param(query, "lines", 200, 1, 1000)
        self._json({"lines": _tail_lines(STATE.log.path, lines)})

    def _watch_get(self) -> None:
        from .indexing_service import watch_status

        self._json(watch_status(STATE.watcher))

    def _pins_get(self) -> None:
        self._json({"pins": self._pins()})

    def _saved_get(self) -> None:
        self._json({"saved": self._saved()})

    def _aliases_get(self) -> None:
        self._json({"aliases": self._aliases()})

    def _autostart_get(self) -> None:
        self._json(autostart.status())

    def _rules_get(self) -> None:
        try:
            rules = read_index_rules(self.config.home, strict=True)
        except (OSError, ValueError) as exc:
            self._error(f"Could not read index rules: {exc}", 500)
            return
        self._json(rules)

    def _portable_get(self) -> None:
        self._json(portable_status(self.config.home))

    @staticmethod
    def _dup_prune_stale_locked(key: tuple) -> None:
        # A changed generation invalidates every older report for this DB.
        # Preserve both report modes for the current generation.
        for old in list(STATE.dup_cache):
            if len(old) == 3 and old[0] == key[0] and old[2] != key[2]:
                del STATE.dup_cache[old]

    @staticmethod
    def _dup_cache_get(store: Store, key: tuple) -> list[dict] | None:
        if key[2] is None:
            return None
        with STATE.dup_lock:
            cached = STATE.dup_cache.get(key)
            if cached is not None:
                return cached  # Existing fast path, no extra filesystem stats.
            if (os.environ.get("AUTOFIND_CURRENT_DUP_CACHE", "0") == "1"
                    and store.index_stamp() == key[2]):
                Handler._dup_prune_stale_locked(key)
            return None

    @staticmethod
    def _dup_cache_put(store: Store, key: tuple, groups: list[dict]) -> None:
        if key[2] is None:
            return
        with STATE.dup_lock:
            # A report that spanned an external commit is not reusable.
            if store.index_stamp() != key[2]:
                return
            if os.environ.get("AUTOFIND_CURRENT_DUP_CACHE", "0") == "1":
                Handler._dup_prune_stale_locked(key)
            if len(STATE.dup_cache) >= DUP_CACHE_SIZE:
                STATE.dup_cache.clear()
            STATE.dup_cache[key] = groups

    def _dup_groups(self, store: Store, mode: str) -> list[dict]:
        """Groups for one mode, memoised until the index file changes."""
        key = (str(self.db_path), mode, store.index_stamp())
        cached = Handler._dup_cache_get(store, key)
        if cached is not None:
            return cached
        if mode == "docs":
            groups = store.duplicate_documents()
        else:
            groups = store.duplicate_images()
        Handler._dup_cache_put(store, key, groups)
        return groups

    def _duplicates(self, query: dict | None = None) -> None:
        """Duplicate report, in two modes.

        `mode=docs` is the fuzzy report: documents whose text is near-identical
        but whose bytes are not. The default stays exact copies of screenshots,
        because the perceptual hash groups things that merely look alike, which
        is not a set a person should delete from.
        """
        mode = ((query or {}).get("mode") or ["images"])[0]
        mode = "docs" if mode == "docs" else "images"
        store = STATE.read_stores.acquire(self._store)
        try:
            self._json({"mode": mode, "groups": self._dup_groups(store, mode)})
        finally:
            STATE.read_stores.release(store)

    def _dup_event(self, payload: dict) -> None:
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self.wfile.write(line.encode("utf-8") + b"\n")
        self.wfile.flush()

    def _dup_progress(self, done: int, total: int) -> None:
        self._dup_event({"type": "progress", "done": done, "total": total})

    def _duplicates_stream(self, query: dict | None = None) -> None:
        """The same report, streamed as newline-delimited JSON.

        The document scan is the slow path, so the response starts as soon as
        the request is accepted: `{"type":"progress","done":N,"total":M}` lines
        arrive while the fingerprints are computed, then one `done` line carries
        the groups. The body is close-delimited (HTTP/1.0), so the client reads
        until EOF — no polling and no SSE reconnect logic.
        """
        mode = ((query or {}).get("mode") or ["images"])[0]
        mode = "docs" if mode == "docs" else "images"
        self._replied = True
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            store = STATE.read_stores.acquire(self._store)
            try:
                if mode == "docs":
                    key = (str(self.db_path), mode, store.index_stamp())
                    cached = Handler._dup_cache_get(store, key)
                    if cached is not None:
                        self._dup_event({"type": "progress", "done": 1, "total": 1})
                        groups = cached
                    else:
                        groups = store.duplicate_documents(progress=self._dup_progress)
                        Handler._dup_cache_put(store, key, groups)
                else:
                    groups = self._dup_groups(store, mode)
                self._dup_event({"type": "done", "mode": mode, "groups": groups})
            finally:
                STATE.read_stores.release(store)
        except ConnectionError:  # the client closed the drawer mid-scan
            return
        except Exception as exc:  # headers are gone; report in-band
            try:
                self._dup_event({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
            except ConnectionError:
                pass

    # ------------------------------------------------------- tags / collections

    def _tags(self) -> None:
        from .user_data_service import tags

        self._json(tags(self._store))

    def _notes(self, query: dict) -> None:
        raw = query.get("ids") or []
        limit = _int_param(query, "limit", 100, 1, 500)
        ids = None
        if raw:
            try:
                ids = sorted({int(item) for item in raw})
            except (TypeError, ValueError):
                self._error("ids must be integers")
                return
        from .user_data_service import notes

        self._json(notes(self._store, ids, limit, _json_text))

    def _reindex_one(self, payload: dict) -> None:
        from .indexing_service import reindex_one

        report = reindex_one(payload, lambda: self._store(readonly=False), self.config)
        if "error" in report:
            self._error(report["error"], report["status"])
            return
        clear_search_cache()
        self._json(report)

    def _index_screenshot(self, payload: dict) -> None:
        from .indexing_service import index_screenshot

        report = index_screenshot(
            payload, self.config.home, self.config, lambda: STATE.job.running, self._write,
        )
        if "error" in report:
            self._error(report["error"], report["status"])
            return
        self._json(report)

    def _set_note(self, payload: dict) -> None:
        raw_id = payload.get("id")
        try:
            file_id = int(raw_id) if raw_id is not None else 0
        except (TypeError, ValueError):
            self._error("id required")
            return
        text = payload.get("text")
        if file_id <= 0 or file_id > 2**63 - 1:
            self._error("id required")
            return
        if text is not None and not isinstance(text, str):
            self._error("text must be a string or null")
            return
        from .user_data_service import set_note

        self._json(set_note(self._write, file_id, text))

    def _tag_colors(self) -> None:
        from .user_data_service import tag_colors

        self._json(tag_colors(self._store))

    def _set_tag_color(self, payload: dict) -> None:
        tag = " ".join(str(payload.get("tag") or "").split())[:64]
        if not tag:
            self._error("tag required")
            return
        color = payload.get("color")
        if color not in (None, "") and (not isinstance(color, str) or re.fullmatch(r"#[0-9a-fA-F]{6}", color) is None):
            self._error("color must be a six-digit hex color or null")
            return
        from .user_data_service import set_tag_color

        self._json(set_tag_color(self._write, tag, color))

    def _collections(self) -> None:
        store = self._store()
        try:
            self._json({"collections": store.collections()})
        finally:
            store.close()

    def _set_tags(self, payload: dict) -> None:
        tag = " ".join(str(payload.get("tag") or "").split())[:64]
        if not tag:
            self._error("tag required")
            return
        raw = payload.get("ids")
        if raw is None and payload.get("id") is not None:
            raw = [payload["id"]]
        try:
            ids = sorted({int(item) for item in (raw or [])})
        except (TypeError, ValueError):
            self._error("ids must be integers")
            return
        if not ids:
            self._error("ids required")
            return
        on = payload.get("on", True) is not False
        from .user_data_service import set_tags

        self._json(set_tags(self._write, ids, tag, bool(on)))

    def _set_collections(self, payload: dict) -> None:
        action = str(payload.get("action") or "create")
        try:
            raw_ids = payload.get("ids") or []
            ids = sorted({int(item) for item in raw_ids})
        except (TypeError, ValueError):
            self._error("ids must be integers")
            return

        if action == "create":
            name = " ".join(str(payload.get("name") or "").split())[:96]
            if not name:
                self._error("name required")
                return
            from .user_data_service import create_collection

            created = create_collection(self._write, name)
            self._json({"id": created, "name": name, "collections": self._collection_list()})
            return

        try:
            collection_id = int(payload.get("id") or 0)
        except (TypeError, ValueError):
            collection_id = 0
        if not collection_id:
            self._error("id required")
            return

        collection_name = None
        if action == "rename":
            collection_name = " ".join(str(payload.get("name") or "").split())[:96]
            if not collection_name:
                self._error("name required")
                return
        elif action in ("add", "remove"):
            if not ids:
                self._error("ids required")
                return
        elif action != "drop":
            self._error("unknown action")
            return
        from .user_data_service import update_collection

        update_collection(self._write, action, collection_id, ids, collection_name)
        self._json({"collections": self._collection_list()})

    def _collection_list(self) -> list[dict]:
        store = self._store()
        try:
            return store.collections()
        finally:
            store.close()

    # --------------------------------------------------------------- hotkeys

    def _hotkeys(self) -> None:
        hotkeys = read_hotkeys(self.config.home)
        self._json({
            "hotkeys": hotkeys,
            "defaults": HOTKEY_DEFAULTS,
            "conflicts": hotkey_conflicts(hotkeys),
            "native_status": read_native_status(self.config.home),
        })

    def _set_hotkeys(self, payload: dict) -> None:
        try:
            hotkeys = save_hotkeys(self.config.home, coerce_hotkeys(payload.get("hotkeys")))
        except OSError:
            self._error("could not save hotkey settings", 500)
            return
        self._json({
            "hotkeys": hotkeys,
            "defaults": HOTKEY_DEFAULTS,
            "conflicts": hotkey_conflicts(hotkeys),
            "native_status": read_native_status(self.config.home),
        })

    # ----------------------------------------------------------------- audit

    def _openapi(self) -> None:
        """Serve the OpenAPI description of this server's own REST surface.

        Generated from `core.openapi`, port-aware, so a tool pointed at the
        running app gets a live, accurate map instead of a stale file.
        """
        from .openapi import document

        port = int(cast("tuple[object, int]", self.server.server_address)[1])
        body = json.dumps(
            document(port),
            ensure_ascii=False, indent=2,
        ).encode("utf-8")
        self._replied = True
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _audit(self) -> None:
        """What the index knows and where it lives.

        This is the honest half of "index encryption": it names the file, its
        size, the personal tables and how many privacy-category files are still
        inside, so a user can see what a backup or a stolen laptop would expose.
        Encryption itself would need SQLCipher (a native dependency), so the
        report states plainly that the file is not encrypted rather than
        pretending a checkbox changed that.
        """
        store = self._store()
        try:
            stats = store.stats()
            # These are counts, not samples: all_tags(1000) and
            # indexed_sensitive(10000) used to cap the report and undercount a
            # real index. Tags are counted per distinct lowercased name, the
            # same grouping all_tags() uses.
            try:
                tag_count = int(store.conn.execute(
                    "SELECT COUNT(*) FROM (SELECT 1 FROM tags GROUP BY af_tag_lower(tag))"
                ).fetchone()[0])
            except sqlite3.Error:
                tag_count = 0
            oldest = store.conn.execute("SELECT MIN(mtime) AS v FROM files").fetchone()
            newest = store.conn.execute("SELECT MAX(mtime) AS v FROM files").fetchone()
            sensitive_count = len(indexed_sensitive(
                store, categories=self.config.privacy_categories
            ))
            personal = {
                "pins": _table_count(store, "pins"),
                "saved": _table_count(store, "saved"),
                "aliases": _table_count(store, "aliases"),
                "tags": tag_count,
                "collections": _table_count(store, "collections"),
            }
        finally:
            store.close()

        db = Path(self.db_path)
        related = {}
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(db) + suffix)
            related[suffix or "main"] = candidate.stat().st_size if candidate.exists() else 0

        self._json({
            "db": str(db),
            "encrypted": store_sealed(str(self.db_path)),
            "sizes": related,
            "total_bytes": sum(related.values()),
            "files": stats.get("files", 0),
            "chunks": stats.get("chunks", 0),
            "images": stats.get("images", 0),
            "vectors": stats.get("vectors", 0),
            "oldest": float(oldest["v"] or 0.0) if oldest else 0.0,
            "newest": float(newest["v"] or 0.0) if newest else 0.0,
            "personal": personal,
            "sensitive": {
                "count": sensitive_count,
                "categories": sorted(self.config.privacy_categories),
                "enabled": bool(self.config.privacy),
            },
            "files_on_disk": {
                "types": str(self.config.home / "types.json"),
                "hotkeys": str(self.config.home / "hotkeys.json"),
                "privacy": str(self.config.home / "privacy.json"),
                "onboarding": str(self.config.home / "onboarding.json"),
            },
        })

    def _run_search(self, query: dict, limit: int | None = None, visual: bool = True,
                    comparison: bool = False) -> dict:
        """Parse the request and run one page.

        Both the window and the export button go through here, so an exported
        CSV lists exactly the rows the screen showed and applies exactly the same
        filters. The store goes back to the read pool before returning; only the
        plain page and the tags map escape.
        """
        text = (query.get("q") or [""])[0].strip()
        if not text:
            return {"text": "", "page": None, "images": [], "tags": {}, "elapsed": 0.0}
        if (query.get("warmup") or [""])[0] not in ("1", "true", "True"):
            _activate_deferred_rank_cache()
        page_limit = limit if limit is not None else _int_param(query, "limit", 12, 1, 50)
        offset = _int_param(query, "offset", 0, 0)
        kind_key = (query.get("kind") or [""])[0]
        folder = (query.get("folder") or [""])[0] or None
        since = (query.get("since") or [""])[0]
        docdate = (query.get("docdate") or ["0"])[0] == "1"
        sort = (query.get("sort") or [""])[0] or None

        parsed = understand(text)
        kinds = KIND_MAP.get(kind_key)
        masks = self._custom_masks(kind_key)
        if not kinds and kind_key == "screenshot":
            # Screenshots are images with telling names (see SCREENSHOT_MASKS).
            kinds = ("image",)
            masks = list(SCREENSHOT_MASKS)
        if kinds:
            _intersect_kind_choice(parsed, kinds)
        if masks:
            parsed.masks = list(masks)
        if folder:
            parsed.in_paths.append(folder)
        since_ts = None
        if since:
            try:
                since_ts = time.mktime(time.strptime(since, "%Y-%m-%d"))
            except ValueError:
                since_ts = None
        if since_ts is not None:
            parsed.modified = _intersect_since(parsed.modified, since_ts)

        embedder = get_embedder("auto", self.config.model_dir)
        store = STATE.read_stores.acquire(self._store)
        started = time.perf_counter()
        suggestion = None
        response_stamp = None
        try:
            response_stamp = _response_cache_stamp(store)
            # The dictionary is expanded before parsing, so `cv` reaches the
            # parser as `резюме` and every filter the UI added stays intact.
            expanded, applied = expand_aliases(store, text)
            if applied:
                parsed = understand(expanded)
                if kinds:
                    _intersect_kind_choice(parsed, kinds)
                if masks:
                    parsed.masks = list(masks)
                if folder:
                    parsed.in_paths.append(folder)
                if since_ts is not None:
                    parsed.modified = _intersect_since(parsed.modified, since_ts)
            page = search_page(
                store, embedder, expanded, limit=page_limit, offset=offset, sort=sort,
                parsed=parsed, load_usage=True, applied=applied,
                doc_dates=docdate, fuzzy_fast=True,
            )
            tags = {} if comparison else store.tags_for(hit.file_id for hit in page.hits)
            # Visual text search only makes sense when the query still has free
            # text and the corpus has images to match against; a pure filter
            # query would send nonsense to the image model, and loading a
            # 100+ MB text tower for a text-only corpus is pure waste.
            images = []
            if visual and parsed.text and store.image_count() > 0:
                visual_embedder = get_visual_embedder(self.config.model_dir)
                images = (
                    visual_text_search(store, visual_embedder, parsed.text or text, limit=8)
                    if getattr(visual_embedder, "supports_text", False)
                    else []
                )
            if not comparison and page.total == 0 and parsed.text:
                # Must run before the store goes back to the pool: a lent Store
                # belongs to one request at a time, and using it after release
                # would race the next request that acquires it.
                try:
                    suggestion = store.did_you_mean(parsed.text)
                except Exception:
                    suggestion = None  # a broken suggestion must not fail the query
            if response_stamp != _response_cache_stamp(store):
                response_stamp = None  # external commit during computation
        finally:
            STATE.read_stores.release(store)
        elapsed = (time.perf_counter() - started) * 1000
        # "Was the query translated?" has one honest answer on this stack: the
        # personal dictionary rewrote it before the embedder saw it. No core
        # embedder translates languages, so never claim one did. An embedder
        # that gains a translation pass can opt in through `query_translated`.
        embedder_translated = bool(getattr(embedder, "query_translated", False))
        translation = {
            "translated": bool(applied) or embedder_translated,
            "by": "personal" if applied else ("embedder" if embedder_translated else None),
            "original": text,
            "rewritten": expanded if applied else text,
        }
        return {
            "text": text,
            "page": page,
            "images": images,
            "tags": tags,
            "elapsed": elapsed,
            "suggestion": suggestion,
            "translation": translation,
            "response_stamp": response_stamp,
        }

    def _autofind_compare_search(self, query: dict) -> None:
        self._search(query, comparison=True)

    def _search(self, query: dict, *, comparison: bool = False) -> None:
        query_key = ("compare:" if comparison else "") + json.dumps(
            query, sort_keys=True, default=str
        )
        text = (query.get("q") or [""])[0].strip()
        warmup = (query.get("warmup") or [""])[0] in ("1", "true", "True")
        record_history = bool(text and len(text) > 2 and not warmup and not comparison)
        with STATE.search_lock:
            has_cached = _cache_may_contain_query(query_key)
            cache_revision = STATE.search_revision
        if has_cached:
            # Borrow the same pool used by actual search. No extra permanent
            # SQLite handle that might block Windows purge/restore operations.
            stamp = None
            try:
                reader = STATE.read_stores.acquire(self._store)
                try:
                    stamp = _response_cache_stamp(reader)
                finally:
                    STATE.read_stores.release(reader)
            except (sqlite3.Error, OSError, RuntimeError):
                pass  # a failed probe must not serve an unverified payload
            cache_key = _response_cache_key(query_key, stamp)
            with STATE.search_lock:
                cached = STATE.search_cache.get(cache_key) if cache_key is not None else None
                cache_revision = STATE.search_revision
            if cached is not None:
                # Legacy data_version hits already imply no intervening
                # history mutation. A verified shared result-clock hit can
                # replay a different query, so record only that new case.
                if record_history and stamp is not None and stamp[0] == "result-clock":
                    self._save_recent_query(text)
                self._send(200, cached)
                return
        # Background warmup and comparison do not alter the user's history.
        if record_history:
            self._save_recent_query(text)
        if comparison:
            from .search_output import comparison_payload

            result = self._run_search(query, visual=False, comparison=True)
            payload = comparison_payload(result)
            self._send_search_result(_response_cache_key(query_key, result.get("response_stamp")),
                                     payload, cache_revision)
            return
        result = self._run_search(query)
        text = result["text"]
        if not text:
            self._json({
                "query": "", "ms": 0, "hits": [], "images": [],
                "translated": False,
                "translation": {"translated": False, "by": None, "original": "", "rewritten": ""},
            })
            return
        from .search_output import results_payload

        payload = results_payload(result, _thumb_url)
        self._send_search_result(_response_cache_key(query_key, result.get("response_stamp")),
                                 payload, cache_revision)

    def _save_recent_query(self, text: str) -> None:
        """History is optional: never make a search wait behind the index writer."""
        # Do not wait on personal writes or open/upgrade a Store here. Search
        # runs under _index_access, which excludes seal/restore transitions.
        if not STATE.write_store_lock.acquire(blocking=False):
            return
        conn = None
        try:
            with _SEAL_LOCK:
                if _SEAL["working"]:
                    return
            # Only open an existing index. SQLite permits WAL readers while
            # another process writes; the 10 ms busy timeout preserves that
            # benefit instead of serializing search behind optional history.
            conn = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=rw", uri=True, timeout=0.010)
            with conn:
                save_search_query(conn, text)
        except (sqlite3.Error, OSError):
            pass
        finally:
            if conn is not None:
                conn.close()
            STATE.write_store_lock.release()

    def _send_search_result(self, cache_key: str | None, payload: dict, cache_revision: int) -> None:
        blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with STATE.search_lock:
            # A search already in flight must not repopulate the cache after a write.
            if cache_key is not None and cache_revision == STATE.search_revision:
                STATE.search_cache[cache_key] = blob
                prune_search_cache()
        self._send(200, blob)

    def _export(self, query: dict) -> None:
        """The current result page as a portable file.

        CSV is the integration format (Excel, Sheets, a script); JSON keeps the
        typed fields for a tool that wants to consume AutoFind rather than read
        a table. The rows come from `_run_search`, so an export can never drift
        from what the screen shows.
        """
        from .search_output import format_file_date

        fmt = ((query.get("format") or ["csv"])[0] or "csv").lower()
        if fmt not in ("csv", "json", "md"):
            fmt = "csv"
        result = self._run_search(query, limit=5000, visual=False)
        page = result["page"]
        if page is None:
            self._error("query required")
            return
        tags = result["tags"]
        rows = page.hits

        if fmt == "json":
            payload = {
                "query": result["text"],
                "total": page.total,
                "exported": len(rows),
                "hits": [
                    {
                        "file_id": hit.file_id,
                        "name": hit.name,
                        "path": hit.path,
                        "kind": hit.kind,
                        "size": hit.size,
                        "mtime": hit.mtime,
                        "score": round(float(hit.score), 6),
                        "opens": hit.opens,
                        "tags": tags.get(hit.file_id, []),
                    }
                    for hit in rows
                ],
            }
            body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            content_type = "application/json; charset=utf-8"
            filename = "autofind-export.json"
        elif fmt == "md":
            lines = [f"# AutoFind: {result['text']}", ""]
            for hit in rows:
                lines.append(f"- **{hit.name}** — `{hit.path}` ({hit.kind}, {hit.size} B)")
                if hit.snippet:
                    lines.append(f"  > {hit.snippet[:160]}")
            body = "\n".join(lines).encode("utf-8")
            content_type = "text/markdown; charset=utf-8"
            filename = "autofind-export.md"
        else:
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            writer.writerow(
                ["name", "path", "kind", "size", "modified", "score", "opens", "tags"]
            )
            for hit in rows:
                writer.writerow([
                    _csv_cell(hit.name),
                    _csv_cell(hit.path),
                    hit.kind,
                    hit.size,
                    format_file_date(hit.mtime),
                    round(float(hit.score), 6),
                    hit.opens,
                    _csv_cell("; ".join(tags.get(hit.file_id, []))),
                ])
            # The BOM is what makes Excel open a UTF-8 CSV as UTF-8 instead of
            # mangling every Cyrillic file name.
            body = buffer.getvalue().encode("utf-8-sig")
            content_type = "text/csv; charset=utf-8"
            filename = "autofind-export.csv"

        self._replied = True
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _stats(self) -> None:
        store = self._store()
        try:
            stats = store.stats()
        finally:
            store.close()
        self._json({"db": str(self.db_path), **stats})

    def _status(self) -> None:
        self._json(system_status.status_report(
            self.config, self.db_path, _default_roots,
            lambda: bool(STATE.watcher and STATE.watcher.state.running),
        ))

    # ------------------------------------------------------------- onboarding

    def _onboarding(self) -> None:
        """State for the first-run screen: what it may offer, and whether to show it."""
        self._json(
            {
                "first_run": not onboarding_done(self.config.home),
                "autostart": autostart.status(),
                "roots": _default_roots(),
                "indexed": self.db_path.exists(),
            }
        )

    def _kensaku_scan(self) -> None:
        from .migrate import scan_report

        self._json(scan_report())

    def _kensaku_compare_status(self) -> None:
        """Whether the read-only Kensaku CLI and its local index are available."""
        from . import kensaku_compare

        try:
            self._json(kensaku_compare.COMPARISON.status())
        except Exception:
            self._json({"available": False, "running": False, "reason": "check_failed"})

    def _kensaku_compare_start(self) -> None:
        """Start the local Kensaku search bridge after an explicit UI opt-in."""
        from . import kensaku_compare

        try:
            self._json(kensaku_compare.COMPARISON.start())
        except kensaku_compare.KensakuCompareError as exc:
            self._json({"available": False, "running": False, "error": exc.code}, 503)
        except Exception:
            self._json({"available": False, "running": False, "error": "start_failed"}, 503)

    def _kensaku_compare_stop(self) -> None:
        """Stop only the Kensaku CLI process started by this AutoFind session."""
        from . import kensaku_compare

        try:
            self._json(kensaku_compare.COMPARISON.stop())
        except Exception:
            self._json({"running": False, "error": "stop_failed"}, 500)

    def _kensaku_compare_search(self, query: dict) -> None:
        """Proxy one read-only query to Kensaku's loopback HTTP search API."""
        from . import kensaku_compare

        text = (query.get("q") or [""])[0].strip()
        if not text:
            self._json({"results": [], "total": 0})
            return
        if len(text) > 2048:
            self._json({"error": "query_too_long"}, 400)
            return
        try:
            limit = int((query.get("limit") or [12])[0])
        except (TypeError, ValueError):
            limit = 12
        try:
            self._json(kensaku_compare.COMPARISON.search(text, limit))
        except kensaku_compare.KensakuCompareError as exc:
            self._json({"error": exc.code}, 502)
        except Exception:
            self._json({"error": "search_failed"}, 502)

    def _kensaku_import(self) -> None:
        if STATE.job.running:
            self._error("indexing is running; try again when it finishes", 409)
            return
        from .migrate import import_discovered

        report = import_discovered(self.db_path, self.config)
        if report["found"]:
            clear_search_cache()
        self._json(report)

    def _onboarding_done(self) -> None:
        if not mark_onboarding_done(self.config.home):
            self._error("Could not save onboarding status", 500)
            return
        self._json({"done": True})

    def _onboarding_reset(self) -> None:
        if not reset_onboarding(self.config.home):
            self._error("Could not reset onboarding status", 500)
            return
        self._json({"done": False})

    def _autostart(self, payload: dict) -> None:
        enabled = bool(payload.get("enabled"))
        if not autostart.supported():
            self._error("autostart is not supported on this system", 400)
            return
        try:
            if enabled:
                autostart.enable()
            else:
                autostart.disable()
        except Exception as exc:
            self._error(f"{type(exc).__name__}: {exc}", 500)
            return
        self._json(autostart.status())

    # ------------------------------------------------------------- background

    def _background_file(self) -> Path | None:
        for extension in BACKGROUND_EXTENSIONS:
            candidate = self.config.home / f"background{extension}"
            if candidate.is_file():
                return candidate
        return None

    def _background(self) -> None:
        """The chosen wallpaper, served from the config directory.

        It lives next to the index rather than in the browser's storage: a 4 MB
        photo in `localStorage` is a quota error waiting to happen, and the file
        then travels with a backup of `~/.autofind` instead of dying with a cache
        clear.
        """
        path = self._background_file()
        if path is None:
            self._error("no background", 404)
            return
        content_type, _ = mimetypes.guess_type(str(path))
        self._send(200, path.read_bytes(), content_type or "image/png")

    def _set_background(self, payload: dict) -> None:
        if payload.get("clear"):
            for extension in BACKGROUND_EXTENSIONS:
                (self.config.home / f"background{extension}").unlink(missing_ok=True)
            self._json({"cleared": True})
            return

        data = str(payload.get("data") or "")
        match = re.match(r"^data:(image/[a-z0-9.+-]+);base64,(.+)$", data, re.S | re.I)
        if not match:
            self._error("expected a base64 image data URL")
            return
        # group() is typed as str | bytes | tuple; this pattern has two
        # groups, so both are plain strings.
        mime = str(match.group(1)).lower()
        encoded = str(match.group(2))
        suffix = BACKGROUND_TYPES.get(mime)
        if suffix is None:
            self._error(f"unsupported image type: {mime}")
            return
        try:
            raw = base64.b64decode(encoded, validate=False)
        except (ValueError, TypeError):
            self._error("image data is not valid base64")
            return
        if not raw:
            self._error("empty image")
            return
        if len(raw) > BACKGROUND_MAX:
            self._error(f"image is larger than {BACKGROUND_MAX // 1048576} MB", 413)
            return

        self.config.ensure_home()
        # One background at a time: writing a new PNG over an old JPG would leave
        # both on disk and the reader picking whichever extension it tries first.
        for other in BACKGROUND_EXTENSIONS:
            (self.config.home / f"background{other}").unlink(missing_ok=True)
        target = self.config.home / f"background{suffix}"
        temporary = target.with_suffix(target.suffix + ".part")
        temporary.write_bytes(raw)
        temporary.replace(target)
        self._json({"url": f"/api/background?v={int(time.time() * 1000)}", "bytes": len(raw)})

    # ------------------------------------------------------------- personal

    def _personal(self) -> None:
        """Everything the empty screen needs, in one round trip.

        The idle screen shows pinned files, saved searches and the dictionary at
        once. Three requests would open the store three times and pay the
        embedder's lazy load three times, which is the difference between a
        screen that appears and one that fades in.
        """
        self._json(
            {
                "pins": self._pins(),
                "saved": self._saved(),
                "aliases": self._aliases(),
                "symbols": self._symbol_count(),
            }
        )

    def _pins(self) -> list[dict]:
        from .user_data_service import pinned_files

        return pinned_files(self._store, _thumb_url)

    def _saved(self) -> list[dict]:
        from .user_data_service import saved_searches

        return saved_searches(self._store)

    def _aliases(self) -> list[dict]:
        from .user_data_service import aliases

        return aliases(self._store)

    def _types(self) -> None:
        try:
            catalog = read_types(self.config.home, strict=True)
        except (OSError, ValueError) as exc:
            self._error(f"Could not read custom file types: {exc}", 500)
            return
        self._json({"types": [item.as_dict() for item in catalog]})

    def _custom_masks(self, kind_key: str) -> list[str]:
        """The filename masks behind a `custom:<id>` tab."""
        if not kind_key.startswith("custom:"):
            return []
        found = find_type(read_types(self.config.home), kind_key.split(":", 1)[1])
        return list(found.masks) if found else []

    def _symbol_count(self) -> int:
        store = self._store()
        try:
            return store.symbol_count()
        finally:
            store.close()

    def _symbols(self, query: dict) -> None:
        needle = (query.get("q") or [""])[0].strip()
        limit = _int_param(query, "limit", 40, 1, 200)
        store = self._store()
        try:
            rows = store.find_symbols(needle, limit) if needle else []
        finally:
            store.close()
        self._json(
            {
                "query": needle,
                "symbols": [
                    {
                        "name": row["name"],
                        "kind": row["kind"],
                        "line": int(row["line"]),
                        "text": row["text"],
                        "file_id": int(row["file_id"]),
                        "path": row["path"],
                    }
                    for row in rows
                ],
            }
        )

    def _write(self, action, invalidate: bool = True):
        """Run one write against the index and commit it.

        Pins, saved searches and dictionary entries are the user's own data, so
        they are committed immediately: a crash two seconds after the star was
        clicked must not lose the star. The connection is one long-lived
        writable Store shared by every request: opening a writable Store runs
        the whole schema script plus WAL setup plus a 32 MB page cache, and
        doing that per request measured 3.7 s of wall time and 3.7 GB of
        allocation churn on the 100k corpus.
        """
        with STATE.write_store_lock:
            with _SEAL_LOCK:
                if _SEAL["working"]:
                    raise RuntimeError("index encryption is changing; retry when it finishes")
            if STATE.write_store is None:
                embedder = get_embedder("auto", self.config.model_dir)
                STATE.write_store = Store(
                    self.db_path, embedder.name, embedder.dim, readonly=False,
                    vector_backend=self.config.vector_backend, ram_bm25=False,
                    # Serving recent searches and pins never touches the hot
                    # vocabulary; the indexer keeps its own big-cache store.
                    cache_kb=-1000,
                )
            try:
                result = action(STATE.write_store)
                STATE.write_store.commit()
            except Exception:
                # The writable Store lives for the whole process: leaving a
                # failed action's transaction open poisons every later write
                # and can commit half of the failed action by accident.
                try:
                    STATE.write_store.rollback()
                except Exception:
                    pass
                raise
            if invalidate:
                clear_search_cache()
            return result

    def _pin(self, payload: dict) -> None:
        from .personal import pin

        raw = payload.get("ids")
        if raw is None and payload.get("id") is not None:
            raw = [payload["id"]]
        try:
            ids = sorted({int(item) for item in (raw or [])})
        except (TypeError, ValueError):
            self._error("ids must be integers")
            return
        if not ids:
            self._error("id required")
            return
        # No `pinned` key means toggle, which is what the star does. In a bulk
        # action a mixed selection is pinned rather than flipped per file: a
        # star that unpins half the rows is not an action a person can predict.
        wanted = payload.get("pinned")
        if wanted is None:
            store = self._store()
            try:
                pinned = store.pinned_ids()
            finally:
                store.close()
            wanted = any(file_id not in pinned for file_id in ids)
        states = self._write(
            lambda store: {file_id: pin(store, file_id, bool(wanted)) for file_id in ids}
        )
        self._json({
            "id": ids[0],
            "ids": ids,
            "pinned": bool(wanted),
            "states": states,
        })

    def _save_search(self, payload: dict) -> None:
        from .personal import save

        query = str(payload.get("query") or "").strip()
        if not query:
            self._error("query required")
            return
        label = str(payload.get("label") or "").strip()
        self._json(self._write(lambda store: save(store, query, label)))

    def _drop_search(self, payload: dict) -> None:
        from .personal import drop

        try:
            saved_id = int(payload.get("id") or 0)
        except (TypeError, ValueError):
            saved_id = 0
        if not saved_id:
            self._error("id required")
            return
        self._json({"dropped": self._write(lambda store: drop(store, saved_id))})

    def _set_alias(self, payload: dict) -> None:
        from .personal import teach

        alias = str(payload.get("alias") or "")
        expand = str(payload.get("expand") or "")
        try:
            self._json(self._write(lambda store: teach(store, alias, expand)))
        except ValueError as exc:
            self._error(str(exc))

    def _drop_alias(self, payload: dict) -> None:
        from .personal import forget

        alias = str(payload.get("alias") or "")
        if not alias:
            self._error("alias required")
            return
        self._json({"dropped": self._write(lambda store: forget(store, alias))})

    def _set_types(self, payload: dict) -> None:
        """Replace the whole catalog, the way the settings editor thinks of it."""
        try:
            catalog = coerce_types(payload.get("types"))
        except ValueError as exc:
            self._error(str(exc))
            return
        try:
            save_types(self.config.home, catalog)
        except OSError as exc:
            self._error(f"Could not save custom file types: {exc}", 500)
            return
        self._json({"types": [item.as_dict() for item in catalog]})

    def _ocr_boxes(self, query: dict) -> None:
        file_id = _int_param(query, "id", 0)
        if file_id < 1:
            self._error("id required")
            return
        from .image_service import ocr_boxes

        self._json(ocr_boxes(
            self._store, file_id, (query.get("q") or [""])[0].lower(), self.config,
            search_query=(query.get("mode") or [""])[0] == "search",
        ))

    def _thumb(self, query: dict) -> None:
        from .image_service import thumbnail

        data = thumbnail(self._store, _int_param(query, "id", 0, 0), self.config,
                         preview=(query.get("preview") or [""])[0] == "1",
                         native=(query.get("native") or [""])[0] == "1")
        if not data:
            self._error("no thumbnail", 404)
            return
        self._send(200, data, "image/png" if data.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg")

    def _images(self, query: dict) -> None:
        from .image_service import image_page

        limit = _int_param(query, "limit", 60, 1, 200)
        offset = _int_param(query, "offset", 0, 0)
        self._json(image_page(self._store, limit, offset, _thumb_url, self.config))

    def _similar(self, query: dict) -> None:
        file_id = _int_param(query, "id", 0, 0)
        visual = get_visual_embedder(self.config.model_dir)
        from .image_service import similar_image_page

        self._json(similar_image_page(self._store, visual, file_id, _thumb_url))

    def _health(self) -> None:
        with _index_access() as allowed:
            if allowed:
                report = system_status.health_report(self._store, SERVER_STARTED, lambda: STATE.job.running)
                STATE.health = report
            else:
                # Health is a liveness probe, not permission to open a reader
                # during VACUUM/encryption/erasure. Preserve the last snapshot.
                report = {"ok": True, "version": _APP_VERSION,
                          "uptime_s": round(time.time() - SERVER_STARTED, 1),
                          "files": STATE.health.get("files", 0),
                          "last_index_age_s": STATE.health.get("last_index_age_s"), "working": True}
            self._json(report)

    def _self_test(self) -> None:
        self._json(system_status.index_self_test(self._store))

    def _seal_status(self) -> None:
        """Paranoid-mode state plus live progress of a running (un)seal."""
        from .vault_service import seal_status

        self._json(seal_status(self.config.home, self.db_path))

    def _set_seal(self, payload: dict) -> None:
        """Start (or reject) an index (un)seal in a background thread.

        Sealing rewrites every content blob and VACUUMs - seconds on a small
        index, minutes on a real one - so the route returns 202 immediately
        and the UI polls `/api/seal` for the progress bar."""
        action = payload.get("action")
        if action not in ("on", "off"):
            self._error("action must be on or off")
            return
        if STATE.job.running:
            self._error("indexing is running; try again when it finishes", 409)
            return
        if STATE.watcher is not None and STATE.watcher.state.running:
            self._error("stop live watching before changing index encryption", 409)
            return
        from .vault_service import start_seal

        report, status = start_seal(action, self.db_path, self.config, evict_caches)
        self._json(report, status)

    def _privacy(self) -> None:
        from .privacy_service import privacy_report

        self._json(privacy_report(
            self._store, self.config.privacy, self.config.privacy_categories,
        ))

    def _screen(self, query: dict) -> None:
        """Screen memory: status, search and guaranteed erase (plan 1.6).

        Every answer is local. `erase` destroys the key first, then the
        ciphertext, so a concurrent reader can never observe a usable key
        with a partially deleted store.
        """
        from .screen_memory import ScreenMemory

        action = (query.get("action") or ["status"])[0]
        # A status poll must never resurrect a key that `erase` destroyed.
        memory = ScreenMemory(self.config.home, create=False)
        if action == "erase" or action == "capture":
            # Destructive and acting operations use POST only: a prefetching
            # browser must never be able to erase the vault with a GET.
            self._json({"error": "use POST for capture/erase"}, 405, {"Allow": "POST, GET"})
        elif action == "search":
            needle = (query.get("q") or [""])[0]
            self._json({"query": needle, "hits": memory.search(needle)})
        elif action == "recent":
            days = _int_param(query, "days", 7, 1, 365)
            self._json({"frames": memory.recent(days=days)})
        else:
            self._json({
                "frames": memory.frame_count(),
                "key_present": memory.key_path.exists(),
                "home": str(self.config.home),
            })

    def _set_privacy(self, payload: dict) -> None:
        """Save the master switch and the selected groups of the guard.

        The change applies to the next scan; files already in the index are
        listed (and removable) through the same response, because silently
        keeping a password store searchable after "turn it on" would be the
        worst possible reading of this setting.
        """
        from .privacy_service import update_privacy

        update_privacy(self.config, payload.get("enabled"), payload.get("categories"))
        self._privacy()

    # -------------------------------------------------- settings / status views

    def _vault_status(self) -> None:
        """Read-only vault state. Never returns key bytes or a passphrase."""
        from .vault_service import status_report

        self._json(
            status_report(
                self.config.home,
                self.db_path,
                bool(os.environ.get(vault_mod.PASSPHRASE_ENV)),
            )
        )

    def _set_vault(self, payload: dict) -> None:
        """Enable the portable passphrase vault, if the vault API allows it."""
        if STATE.job.running or (STATE.watcher is not None and STATE.watcher.state.running):
            self._error("stop indexing and live watching before changing the vault", 409)
            return
        if str(payload.get("action") or "passphrase") != "passphrase":
            self._error("action must be passphrase")
            return
        secret = payload.get("passphrase")
        if not isinstance(secret, str) or len(secret) < 8:
            self._error("passphrase must be at least 8 characters")
            return
        try:
            vault_mod.enable_passphrase(self.config.home, secret)
        except vault_mod.VaultError as exc:
            message = str(exc)
            self._error(message, 409 if "already exists" in message else 400)
            return
        except OSError as exc:
            self._error(f"{type(exc).__name__}: {exc}", 500)
            return
        self._vault_status()

    def _backup_status(self) -> None:
        from .transfer import backup_status

        self._json(backup_status(self.db_path, self.config.home))

    def _run_backup(self, payload: dict) -> None:
        from .transfer import BackupDestinationError, create_backup

        raw = payload.get("to") or payload.get("destination") or payload.get("to_dir")
        if not isinstance(raw, str) or not raw.strip():
            self._error("destination (to) required")
            return
        destination = Path(raw.strip()).expanduser()
        if not destination.is_absolute() or len(str(destination)) > MAX_PATH_CHARS:
            self._error("destination must be an absolute path")
            return
        try:
            report = create_backup(self.db_path, self.config.home, destination)
        except BackupDestinationError as exc:
            self._error(str(exc))
            return
        except (OSError, ValueError) as exc:
            self._error(f"{type(exc).__name__}: {exc}", 500)
            return
        self._json(report)

    def _similar_files(self, query: dict) -> None:
        file_id = _int_param(query, "id", 0, 0)
        limit = _int_param(query, "limit", 12, 1, 50)
        if not file_id:
            self._error("id required")
            return
        from .search_output import similar_files

        self._json(similar_files(self._store, file_id, limit, _thumb_url))

    def _history(self, query: dict) -> None:
        limit = _int_param(query, "limit", 10, 1, 50)
        from .user_data_service import search_history

        self._json(search_history(self._store, limit))

    def _recent(self, query: dict) -> None:
        limit = _int_param(query, "limit", 20, 1, 60)
        kind_key = (query.get("kind") or [""])[0]
        ascending = (query.get("order") or [""])[0] == "asc"
        from .user_data_service import recent_files

        self._json(recent_files(
            self._store, limit, kind_key, ascending, KIND_MAP,
            _looks_like_screenshot, _thumb_url,
        ))

    def _rules(self) -> None:
        Handler._rules_get(self)

    def _set_rules(self, payload: dict) -> None:
        try:
            data = save_index_rules(self.config.home, payload)
        except (OSError, ValueError) as exc:
            self._error(f"{type(exc).__name__}: {exc}")
            return
        self._json(data)

    def _exclusions(self) -> None:
        try:
            rules = read_index_rules(self.config.home, strict=True)
        except (OSError, ValueError) as exc:
            self._error(f"Could not read index rules: {exc}", 500)
            return
        self._json({"exclusions": rules["exclusions"]})

    def _set_exclusions(self, payload: dict) -> None:
        raw = payload.get("exclusions")
        if raw is None:
            raw = payload.get("patterns")
        try:
            patterns = normalise_patterns(raw)
        except ValueError as exc:
            self._error(str(exc))
            return
        try:
            saved = save_index_rules(self.config.home, {"exclusions": patterns})
        except (OSError, ValueError) as exc:
            self._error(f"{type(exc).__name__}: {exc}")
            return
        self._json({"exclusions": saved["exclusions"]})

    def _privacy_categories(self) -> None:
        from .privacy_service import categories_report

        self._json(categories_report(self.config.privacy, self.config.privacy_categories))

    def _set_privacy_categories(self, payload: dict) -> None:
        raw = payload.get("categories")
        if not isinstance(raw, list):
            self._error("categories must be a list")
            return
        from .privacy_service import update_categories

        unknown = update_categories(self.config, payload.get("enabled"), raw)
        if unknown:
            self._error("unknown categories: " + ", ".join(unknown))
            return
        self._privacy_categories()

    def _reindex_folder(self, payload: dict) -> None:
        from .indexing_service import start_folder_reindex

        result = start_folder_reindex(payload, self.config, self.db_path, STATE.job)
        status = result.pop("status")
        if "error" in result:
            self._error(result["error"], status)
            return
        self._json({"started": result["started"], "roots": result["roots"]}, status)

    def _drop_note(self, payload: dict) -> None:
        raw_id = payload.get("id")
        try:
            file_id = int(raw_id) if raw_id is not None else 0
        except (TypeError, ValueError):
            self._error("id required")
            return
        from .user_data_service import drop_note

        self._json(drop_note(self._write, file_id))

    def _preview(self, query: dict) -> None:
        file_id = _int_param(query, "id", 0, 0)
        limit = _int_param(query, "chars", 1600, 1, 8000)
        requested_query = (query.get("q") or [""])[0][:512]
        from .image_service import file_preview

        report = file_preview(self._store, file_id, limit, requested_query, _thumb_url, self.config)
        if report is None:
            self._error("unknown file", 404)
            return
        self._json(report)

    def _open_file(self, query: dict, reveal: bool) -> None:
        file_id = _int_param(query, "id", 0, 0)
        from .file_service import resolve_open_target

        target = resolve_open_target(self._store, file_id, reveal)
        if "error" in target:
            self._error(target["error"], target["status"])
            return
        path = target["path"]
        # Snapshot the windows before the spawn: the one that appears next is the
        # one to bring forward. This is why the open endpoint knows the HWND at
        # all — Windows gives the foreground to the browser it already had.
        before = _window_handles()
        parent = Path(path).parent
        try:
            if sys.platform == "win32":
                if reveal:
                    subprocess.Popen(["explorer", "/select,", str(Path(path))])
                else:
                    os.startfile(path)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", path] if reveal else ["open", path])
            else:
                subprocess.Popen(["xdg-open", str(Path(path).parent if reveal else path)])
        except OSError as exc:
            self._error(f"cannot open: {exc}", 500)
            return
        if before is not None:
            threading.Thread(
                target=_raise_opened_window,
                args=(before, (Path(path).stem, parent.name)),
                daemon=True,
                name="af-focus",
            ).start()
        # Frecency is fed by real opens only, so "show in folder" must not count:
        # a file you reveal to delete it is not a file you care about.
        if not reveal:
            # record_open writes; a read-only connection would swallow the
            # update and the frecency bonus would silently never move.
            try:
                self._write(lambda store: store.record_open(file_id))
            except Exception:
                pass  # a locked index must not fail the open
        self._json({"ok": True})

    def _static(self, route: str) -> None:
        relative = "index.html" if route in ("/", "") else unquote(route.lstrip("/"))
        target = (WEB_DIR / relative).resolve()
        if not target.is_relative_to(WEB_DIR.resolve()) or not target.is_file():
            self._error("not found", 404)
            return
        content_type, _ = mimetypes.guess_type(str(target))
        body = target.read_bytes()
        if content_type == "text/html":
            # Only a page served from this origin can read the token out of
            # its own DOM; another origin sees an opaque document.
            body = _inject_session_token(body)
        self._send(200, body, content_type or "application/octet-stream")

    # ----------------------------------------------------------------- POST

    @_owned_request
    def do_POST(self) -> None:
        # Unlike GET, POST used to let any handler exception escape: the client
        # got a reset connection instead of a JSON error. Keep the transport
        # boundary consistent for both verbs.
        _maybe_evict()
        self._replied = False
        try:
            self._do_post()
        except Exception as exc:
            STATE.log.write(f"POST {self.path} failed: {type(exc).__name__}: {exc}", level="error")
            if not self._replied:
                self._error(f"{type(exc).__name__}: {exc}", 500)

    def _reject_unread_post(self, message: str, status: int = 400) -> None:
        """Close a denied POST without mistaking its body for another request.

        Windows can reset the response if a small, separately-arriving body
        is still unread when the socket closes. Discard only an unambiguous,
        bounded frame, under one absolute deadline (not a timeout per byte).
        Never parse or dispatch any of its content.
        """
        self.close_connection = True
        lengths = self.headers.get_all("Content-Length") or []
        if (self.headers.get("Transfer-Encoding") is None and len(lengths) == 1
                and re.fullmatch(r"[0-9]{1,8}", lengths[0].strip())):
            length = int(lengths[0])
            if 0 < length <= REJECT_DRAIN_BYTES:
                previous = self.connection.gettimeout()
                deadline = time.monotonic() + REJECT_DRAIN_SECONDS
                try:
                    reader = cast(io.BufferedReader, self.rfile)
                    while length:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self.connection.settimeout(remaining)
                        block = reader.read1(length)
                        if not block:
                            break
                        length -= len(block)
                except (OSError, ValueError):
                    pass  # a slow/disconnected peer must not delay rejection
                finally:
                    self.connection.settimeout(previous)
        self._json({"error": message}, status, {"Connection": "close"})

    def _do_post(self) -> None:
        if not self._host_ok():
            self._reject_unread_post("bad host", 403)
            return
        try:
            parsed = urlparse(self.path)
        except ValueError:
            self._reject_unread_post("invalid request target")
            return
        if not self._api_gate(parsed.path, unread_post=True):
            return
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json" and not self.headers.get("Origin"):
            # Ambient POSTs (scripts/curl) must declare JSON. A browser always
            # sends Origin on POST and `_host_ok` already pinned it to this
            # exact host:port, so same-origin UI calls that post `{}` without a
            # Content-Type keep working while a cross-site form cannot reach
            # any write route.
            self._reject_unread_post("Content-Type must be application/json", 415)
            return
        # The stdlib handler does not decode a chunked request body. Refuse
        # transfer coding and ambiguous framing rather than parse leftovers.
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None:
            self._reject_unread_post("Transfer-Encoding is not supported")
            return
        if len(lengths) > 1:
            self._reject_unread_post("invalid content length")
            return
        try:
            raw_length = lengths[0].strip() if lengths else "0"
            if not re.fullmatch(r"-?[0-9]+", raw_length):
                raise ValueError("invalid length")
            length = int(raw_length)
        except (TypeError, ValueError):
            self._reject_unread_post("invalid content length")
            return
        if length < 0 or length > MAX_POST_BYTES:
            self._reject_unread_post("payload too large", 413)
            return
        raw = self.rfile.read(length) if length else b"{}"
        if length and len(raw) != length:
            # EOF before the declared frame: even valid-looking partial JSON
            # is not an authorized complete request.
            self.close_connection = True
            self._json({"error": "incomplete request body"}, 400, {"Connection": "close"})
            return
        try:
            payload = json.loads(raw or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._error("invalid json")
            return

        entry = POST_ROUTES.get(parsed.path)
        if entry is None:
            self._error("unknown route", 404)
            return
        method, argument = entry
        handler = getattr(self, method)
        if parsed.path != "/mcp" and not isinstance(payload, dict):
            self._error("object body required")
            return
        def dispatch():
            if argument == "payload":
                handler(payload)
            else:
                handler()
        # Serialize starts of index-changing operations against the seal worker.
        if method in {"_set_seal", "_post_index", "_reindex", "_reindex_folder",
                      "_reindex_one", "_index_screenshot", "_watch", "_delete_files",
                      "_purge", "_kensaku_import", "_set_vault"}:
            with INDEX_OPERATIONS_LOCK:
                if method in {"_set_seal", "_purge", "_set_vault"}:
                    with _reserve_seal(require_idle=method != "_set_seal") as reserved:
                        if not reserved:
                            self._error("index is in use; retry when the current request finishes", 409)
                            return
                        dispatch()
                else:
                    with _index_access() as allowed:
                        if not allowed:
                            self._error("index encryption is changing; retry when it finishes", 409)
                            return
                        dispatch()
        elif method == "_post_screen":
            with SCREEN_MEMORY_LOCK:
                dispatch()
        elif method == "_post_focus":
            dispatch()
        else:
            with _index_access() as allowed:
                if not allowed:
                    self._error("index encryption is changing; retry when it finishes", 409)
                    return
                dispatch()

    # ------------------------------------------------------- POST adapters

    def _open_payload(self, payload, reveal: bool) -> None:
        """The only way in: a JSON POST.

        A cross-site form cannot produce that content type, and a cross-site
        fetch cannot reach it without the session token — so the
        download→execute chain that started with
        `<img src=".../api/open?id=1">` is closed twice over.
        """
        if not isinstance(payload, dict):
            self._error("object body required")
            return
        self._open_file({"id": [str(payload.get("id") or 0)]}, reveal=reveal)

    def _post_open(self, payload) -> None:
        self._open_payload(payload, reveal=False)

    def _post_reveal(self, payload) -> None:
        self._open_payload(payload, reveal=True)

    def _post_screen(self, payload) -> None:
        from .screen_memory import ScreenMemory

        action = str(payload.get("action") or "status")
        if action not in ("erase", "capture", "capture_text"):
            self._error("unknown screen action")
            return
        if action == "capture_text" and not str(payload.get("text") or "").strip():
            self._error("text required")
            return
        memory = ScreenMemory(self.config.home, create=action != "erase")
        if action == "erase":
            self._json(memory.erase_all())
        elif action == "capture":
            self._json(memory.capture_screen(config=self.config))
        elif action == "capture_text":
            text = str(payload.get("text") or "")
            if not text.strip():
                self._error("text required")
                return
            self._json({"id": memory.capture_text("api", text), "text": text})
        else:
            self._error("unknown screen action")

    def _post_index(self, payload) -> None:
        from .indexing_service import start_index

        result = start_index(payload, self.config, self.db_path, STATE.job)
        status = 202 if result["started"] else result.get("status", 409)
        if result.get("error"):
            self._error(result["error"], status)
            return
        response = {"started": result["started"], "roots": result["roots"]}
        if result["started"]:
            # All index starts are serialized by INDEX_OPERATIONS_LOCK.
            response["job_id"] = STATE.job.job_id
        self._json(response, status)

    def _cancel_index(self, payload) -> None:
        job_id = payload.get("job_id")
        if (payload.keys() != {"job_id"} or not isinstance(job_id, str)
                or not re.fullmatch(r"[a-f0-9]{32}", job_id)):
            self._error("current job_id required")
        elif not STATE.job.request_cancel(job_id):
            self._error("this index job is no longer cancellable", 409)
        else:
            self._json({"cancel_requested": True}, 202)

    def _post_focus(self) -> None:
        # A second launch asks the running app to come forward instead of
        # starting a rival instance with its own port and its own index.
        if Handler.focus_hook is None:
            self._error("not running as an app", 404)
        else:
            Handler.focus_hook()
            self._json({"focused": True})

    # ------------------------------------------------------------------- MCP

    def _mcp(self, payload) -> None:
        """Streamable-HTTP transport for the MCP server.

        The same JSON-RPC handler as `autofind mcp`, served on the port the app
        already listens on. A bearer token is required because binding to
        127.0.0.1 is not a security boundary on a machine with a browser: any
        page can POST to localhost, and the index is the user's whole disk.
        """
        if not _mcp_token_ok(self.headers.get("Authorization")):
            self._json({"error": "unauthorized"}, 401)
            return

        is_batch = isinstance(payload, list) and bool(payload)
        messages = payload if is_batch else [payload]
        responses = []
        for message in messages:
            try:
                # McpServer keeps one Store for its lifetime; check_same_thread
                # is off, but that removes the error, not the race. Serialize
                # tool calls so two HTTP requests cannot use it at once.
                with MCP_LOCK:
                    if STATE.mcp is None:
                        from .mcp import McpServer

                        if STATE.deferred_warm is not None:
                            STATE.mcp = McpServer(self.db_path, self.config,
                                                  before_search=_activate_deferred_rank_cache)
                        else:
                            STATE.mcp = McpServer(self.db_path, self.config)
                    response = STATE.mcp.handle(message)
            except Exception as exc:  # a bad call must not drop the session
                response = {
                    "jsonrpc": "2.0",
                    "id": message.get("id") if isinstance(message, dict) else None,
                    "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"},
                }
            if response is not None:
                responses.append(response)

        if not responses:
            # Notifications get 202 and no body, per the transport spec.
            self._replied = True
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps(responses if is_batch else responses[0],
                          ensure_ascii=False).encode("utf-8")
        accept = (self.headers.get("Accept") or "").lower()
        if "text/event-stream" in accept:
            # Some clients only speak SSE; one event, then close.
            self._replied = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body) + 8))
            self.end_headers()
            self.wfile.write(b"data: " + body + b"\n\n")
            return
        self._replied = True
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _watch(self, payload: dict) -> None:
        from .indexing_service import configure_watcher

        snapshot, error = configure_watcher(
            payload, self.config, self.db_path, STATE, _default_roots, STATE.log.write,
            on_batch=lambda *_: clear_search_cache(),
        )
        if error:
            self._error(error)
            return
        self._json(snapshot)

    def _delete_files(self, payload: dict) -> None:
        """Permanently delete checked files and drop them from the index.

        The UI sends index ids, never paths: a page cannot ask the app to delete
        something the user never scanned. A file already gone from disk is still
        removed from the index, so the duplicate report converges on reality.
        """
        if STATE.job.running:
            self._error("indexing is running; try again when it finishes", 409)
            return
        raw = payload.get("ids")
        if not isinstance(raw, list) or any(type(item) is not int or item <= 0 or item > 2**63 - 1 for item in raw):
            self._error("ids must be a list of positive integers")
            return
        ids = sorted(set(raw))
        if not ids:
            self._error("ids required")
            return

        deleted = 0
        missing = 0
        failed = []
        store = self._store(readonly=False)
        try:
            for file_id in ids:
                row = store.file_by_id(file_id)
                if row is None:
                    missing += 1
                    continue
                path = Path(row["path"])
                try:
                    try:
                        metadata = path.lstat()
                    except FileNotFoundError:
                        metadata = None
                    if metadata is not None:
                        # A stale index row must never authorize deleting a directory
                        # or a symlink substituted for the scanned regular file.
                        if not stat.S_ISREG(metadata.st_mode):
                            raise OSError("indexed path is no longer a regular file")
                        _trash_path(path)
                except OSError as exc:
                    failed.append({"id": file_id, "error": str(exc)})
                    continue
                store.drop_file(file_id)
                deleted += 1
            store.commit()
        finally:
            store.close()
        clear_search_cache()
        self._json({"deleted": deleted, "missing": missing, "failed": failed})

    def _purge(self) -> None:
        if STATE.job.running:
            self._error("indexing is running; try again when it finishes", 409)
            return
        if STATE.watcher is not None and STATE.watcher.state.running:
            self._error("stop live watching before privacy purge", 409)
            return
        from .privacy_service import purge

        evict_caches("privacy purge")
        embedder = get_embedder("auto", self.config.model_dir)
        result = purge(
            lambda: Store(
                self.db_path, embedder.name, embedder.dim,
                vector_backend=self.config.vector_backend,
            ),
            self.config.privacy_categories,
        )
        clear_search_cache()
        self._json(result)

    def _reindex(self) -> None:
        from .indexing_service import reindex_index

        result = reindex_index(self._store, self.config, self.db_path, STATE.job)
        status = result["status"]
        if "error" in result:
            self._error(result["error"], status)
            return
        self._json({"started": result["started"], "roots": result["roots"]}, status)

# FOLDERID_* for the four roots a fresh install offers. English names alone
# fail on a localized Windows ("Документы", "Загрузки", ...); the Known Folder
# API returns the real path regardless of the display language.
_KNOWN_FOLDERS = {
    "Documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "Downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "Desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "Pictures": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
}
_LOCALIZED_NAMES = {
    "Documents": ("Documents", "Документы"),
    "Downloads": ("Downloads", "Загрузки"),
    "Desktop": ("Desktop", "Рабочий стол"),
    "Pictures": ("Pictures", "Изображения"),
}


@lru_cache(maxsize=8)
def _known_folder_path(folder_id: str) -> str | None:
    """Resolve one Known Folder GUID on Windows; None elsewhere/on failure."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = (
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            )

        raw = uuid.UUID(folder_id)
        guid = GUID(raw.time_low, raw.time_mid, raw.time_hi_version,
                    (ctypes.c_ubyte * 8)(*raw.bytes[8:]))
        get_path = ctypes.windll.shell32.SHGetKnownFolderPath
        get_path.restype = ctypes.c_long
        get_path.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD,
                             wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)]
        out = ctypes.c_wchar_p()
        if get_path(ctypes.byref(guid), 0, None, ctypes.byref(out)) != 0:
            return None
        try:
            return str(out.value) if out.value else None
        finally:
            ctypes.windll.ole32.CoTaskMemFree(out)  # type: ignore[arg-type]
    except Exception:
        return None


def _default_roots() -> list[str]:
    """Folders worth indexing on a fresh install, in the user's language."""
    home = Path.home()
    found: dict[str, Path] = {}
    for key, folder_id in _KNOWN_FOLDERS.items():
        known = _known_folder_path(folder_id)
        if known and Path(known).is_dir():
            found[key] = Path(known)
        else:
            for name in _LOCALIZED_NAMES[key]:
                candidate = home / name
                if candidate.is_dir():
                    found[key] = candidate
                    break
    pictures = found.get("Pictures", home / "Pictures")
    candidates = [found[key] for key in ("Documents", "Downloads", "Desktop") if key in found]
    candidates += [pictures / "Screenshots", pictures / "Скриншоты", pictures]
    # Screenshots already sits inside Pictures: listing both made the panel's
    # folder list show the same tree twice and walk every screenshot twice.
    return dedupe_roots(str(path) for path in candidates if path.is_dir())


def _retire_server(lifetime: ServerLifetime, state: AppState, db_path: Path, home: Path, port: int) -> None:
    # The listener is closed even when a job still holds the profile lock.
    # Do not advertise a dead port to the warm CLI during retirement.
    port_file = home / "app.port"
    try:
        if port_file.read_text(encoding="utf-8").strip() == str(port):
            port_file.unlink(missing_ok=True)
    except OSError:
        pass

    def external_idle() -> bool:
        watcher = state.watcher
        if watcher is not None:
            watcher.stop(timeout=0)
            if watcher._thread is not None and watcher._thread.is_alive():
                return False
            state.watcher = None
        if state.job.thread is not None and state.job.thread.is_alive():
            return False
        with _INDEX_ACCESS_LOCK, _SEAL_LOCK:
            return not (_active_index_accesses or _seal_reserved or _SEAL["working"])

    def cleanup() -> None:
        # Arrival is closed and all handlers, background threads, watcher,
        # indexing job and seal worker are drained. Retire global data only now.
        if STATE is not state:
            raise RuntimeError("server profile changed before retirement")
        # Comparison is opt-in and belongs to the retired listener. Closing the
        # server must not carry a live child/token into the next profile.
        if f"{__package__}.kensaku_compare" in sys.modules:
            from . import kensaku_compare

            kensaku_compare.COMPARISON.close()
        shutdown_read_stores()
        evict_caches("shutdown")
        with MCP_LOCK:
            if state.mcp is not None:
                state.mcp.close()
                state.mcp = None
        if state.reader is not None:
            state.reader.close()
            state.reader = None
        from . import vectors
        vectors.PACKS.drop(db_path)
        clear_bm25_cache()
        vault_mod.install(None)
        Handler.focus_hook = None
        state.log.write("server stopped")

    lifetime.retire(external_idle, cleanup)


def start_server(
    db_path: Path,
    config: IndexConfig,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
) -> tuple[ThreadingHTTPServer, str]:
    """Bind exactly one process-owned index profile and its HTTP listener.

    Store, vault and native caches are process-wide. Multiple profiles may
    run in separate processes, but a second listener here cannot safely own
    the same state. Refuse even a partially retired owner until all work ends.
    """
    global STATE, SERVER_STARTED, _active_lifetime
    with _OWNER_LOCK:
        if _active_lifetime is not None and not _active_lifetime.closed.is_set():
            raise RuntimeError("AutoFind already has an active or retiring server in this process")
        lifetime = ServerLifetime()
        state = _new_state(config.home, lifetime)
        state.mcp_token = mcp_token(config)
        state.session_token = _new_session_token()
        # A listener's handler class cannot be rebound by another start.
        bound_handler = type("ProfileHandler", (Handler,), {"config": config, "db_path": db_path})
        server = None
        retire_port = port
        for candidate in range(port, port + 20):
            try:
                server = ManagedHTTPServer((host, candidate), bound_handler, lifetime,
                                           lambda: _retire_server(lifetime, state, db_path, config.home, retire_port))
                break
            except OSError:
                continue
        if server is None:
            raise RuntimeError("no free port in range")
        try:
            # A key may already be loaded for this exact profile (portable
            # passphrase UI). Never carry another profile's key across binds.
            if vault_mod.current_for(config.home) is None:
                vault_mod.install(None)
                try:
                    vault_mod.try_autoload(config.home)
                except vault_mod.VaultError:
                    pass
            with _SEAL_LOCK:
                _SEAL.update(working=False, action=None, done=0, total=0, stage="", error=None)
            STATE = state
            SERVER_STARTED = time.time()
            _active_lifetime = lifetime
            Handler.focus_hook = None
        except BaseException:
            # No owner published or request admitted: release only the bound
            # socket, not global state from a previous server.
            ThreadingHTTPServer.server_close(server)
            raise
        bound_port = retire_port = server.server_address[1]
        idle_name_seconds = _idle_name_cache_seconds()
        if idle_name_seconds:
            try:
                lifetime.spawn("autofind-idle-name-cache", _idle_name_cache_loop, (lifetime, idle_name_seconds))
            except RuntimeError:
                pass  # a failed optional worker must not block a bound listener
        return server, f"http://{host}:{bound_port}/"


def prewarm(db_path: Path, config: IndexConfig) -> None:
    """Start a cancellable, server-owned background warm-up."""
    lifetime = _active_lifetime
    if lifetime is not None:
        lifetime.spawn("autofind-prewarm", _prewarm, (db_path, config))
    else:
        # Only the server uses this entry in production; retain standalone
        # compatibility without leaving a background task to cross profiles.
        _prewarm(db_path, config)


def _startup_self_test(db_path: Path) -> None:
    """A bounded integrity scan, off the boot path (thread) and quiet when fine.

    Problems are printed once: a corrupted index should be noticed the day it
    happens, not when a user searches for something and gets nothing.
    """
    # Like the startup migration and ordinary search, diagnostics must not
    # open the index during exclusive seal, restore or purge operations.
    with _index_access() as allowed:
        if not allowed:
            return
        try:
            from .doctor import self_test

            result = self_test(db_path)
            if not result["ok"]:
                for problem in result["problems"]:
                    print(f"index self-test: {problem}", flush=True)
                    STATE.log.write(f"index self-test: {problem}", level="error")
                print(
                    "run `autofind doctor` for the full report; "
                    "re-index (`autofind index <folder> --prune`) to rebuild",
                    flush=True,
                )
        except Exception:
            pass  # the self-test must never block the app from starting


# Importing the self-test's doctor/OCR stack competes with the first search.
# Schedule on startup, after the first request; skip during exclusive maintenance.
STARTUP_SELF_TEST_DELAY_S = 1.0


# Evergreen warm-up terms only: no dates, no machine-specific paths, and a
# bounded number of HTTP requests on every boot.
PREWARM_COMMON_QUERIES = ("invoice", "config", "README", "auth", "report", "search", "test", "договор")
PREWARM_RECENT_QUERIES = 5
PREWARM_QUERY_CACHE_DELAY_S = 0.25


def _prewarm_query_cache(port: int, lifetime: ServerLifetime | None = None) -> None:
    """Re-run a few likely searches behind the boot screen.

    The result cache is keyed by query and safe to fill from a local request;
    warming it here makes the first keystroke of a session as fast as a repeat.
    """
    import urllib.parse
    import urllib.request

    def superseded() -> bool:
        return STATE.job.running or (lifetime is not None and lifetime.stop.is_set())

    try:
        if superseded():
            return
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/api/stats", timeout=15) as response:
            stats = json.loads(response.read())
        # An empty first-run index cannot supply a useful search result.
        # Do not compete with the onboarding index job for CPU or memory.
        if stats.get("files") == 0 or superseded():
            return
        recent = [item.get("q") or "" for item in stats.get("recent_searches", [])[:PREWARM_RECENT_QUERIES]]
        for query in dict.fromkeys(list(PREWARM_COMMON_QUERIES) + recent):
            if superseded():
                return
            query = query.strip()
            if not query:
                continue
            params = {"q": query, "limit": "12", "warmup": "1"}
            url = f"{base}/api/search?" + urllib.parse.urlencode(params)
            try:
                with urllib.request.urlopen(url, timeout=20) as response:
                    response.read()
            except Exception:
                pass
        # Folder scope is a separate cache key. Use this machine's real roots
        # instead of a hardcoded developer path (which also leaked a username).
        for folder in _default_roots()[:2]:
            if superseded():
                return
            params = {"q": "report", "limit": "12", "folder": folder, "warmup": "1"}
            try:
                url = f"{base}/api/search?" + urllib.parse.urlencode(params)
                with urllib.request.urlopen(url, timeout=20) as response:
                    response.read()
            except Exception:
                pass
    except Exception:
        pass


def _prewarm_query_cache_after_ready(port: int, lifetime: ServerLifetime | None = None) -> None:
    """Keep optional query-cache searches off the readiness path."""
    deadline = time.monotonic() + 60.0
    while not STATE.ready.get("ready"):
        if time.monotonic() >= deadline:
            return
        if lifetime is not None and lifetime.stop.wait(.01):
            return
        if lifetime is None:
            time.sleep(.01)
    if lifetime is not None:
        if lifetime.stop.wait(PREWARM_QUERY_CACHE_DELAY_S):
            return
    else:
        time.sleep(PREWARM_QUERY_CACHE_DELAY_S)
    policy = STATE.deferred_warm
    if policy is None or not policy.accepted:
        _prewarm_query_cache(port, lifetime)


def _reclassify_kinds_quietly(db_path: Path) -> None:
    """Apply new extension rules to files indexed last week.

    Runs behind the boot screen: on 52k files it took ~13 s, and the window
    cannot open until the socket is bound, so doing it first made every start
    feel like a hang. A locked or read-only database must not stop the server.
    """
    with _index_access() as allowed:
        if not allowed:
            return
        try:
            from .store import reclassify_kinds

            changed = reclassify_kinds(db_path)
            if changed:
                clear_search_cache()
                STATE.log.write(f"reclassified {changed} file(s) with current extractors")
        except Exception:
            pass


STARTUP_RECLASSIFY_DELAY_S = 0.25


def _reclassify_kinds_after_startup_delay(db_path: Path) -> None:
    """Let the first full search finish before background reclassification."""
    time.sleep(STARTUP_RECLASSIFY_DELAY_S)
    _reclassify_kinds_quietly(db_path)


def serve(
    db_path: Path,
    config: IndexConfig,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    open_browser: bool = False,
    url_path: str = "/",
) -> None:
    # Native WebView2 launches this server (not run_app), so it must hold the
    # same profile lock as the Python GUI. Restore and a second server cannot
    # then replace files under live SQLite/mmap handles.
    from .applock import release, try_acquire

    lock = try_acquire(config.home)
    if lock is None:
        raise RuntimeError("AutoFind is already running for this data directory")
    lease = ProfileRelease(lambda: release(lock))
    try:
        _serve_locked(db_path, config, host, port, open_browser, url_path, lease)
    finally:
        lease.release_if_unclaimed()


def _serve_locked(
    db_path: Path,
    config: IndexConfig,
    host: str,
    port: int,
    open_browser: bool,
    url_path: str,
    lease: ProfileRelease | None = None,
) -> None:
    server, url = start_server(db_path, config, host=host, port=port)
    lifetime = cast(ManagedHTTPServer, server).lifetime
    try:
        if lease is not None:
            lifetime.adopt(lease)
        bound_port = server.server_address[1]
        port_file = config.home / "app.port"
        try:
            if db_path.resolve() == config.db_path.resolve():
                port_file.write_text(str(bound_port), encoding="utf-8")
            else:
                port_file.unlink(missing_ok=True)
        except OSError:
            pass
        print(f"AutoFind UI  ->  {url}", flush=True)
        print(f"index       ->  {db_path}", flush=True)
        print(f"mcp (http)  ->  {url}mcp  (bearer token in {config.home / 'mcp_token'})", flush=True)
        from .deferred_prewarm import DeferredWarm, requested
        if requested(config.home, open_browser):
            STATE.deferred_warm = DeferredWarm()
        prewarm(db_path, config)
        lifetime.spawn("autofind-reclassify", _reclassify_kinds_quietly, (db_path,), STARTUP_RECLASSIFY_DELAY_S)
        lifetime.spawn("autofind-query-cache", _prewarm_query_cache_after_ready, (bound_port, lifetime))
        lifetime.spawn("autofind-selftest-delay", _startup_self_test, (db_path,), STARTUP_SELF_TEST_DELAY_S)
        STATE.log.write(f"server started at {url}, index {db_path}")

        def checkpoint_loop() -> None:
            while not lifetime.stop.wait(WAL_CHECKPOINT_INTERVAL_S):
                with _index_access() as allowed:
                    if allowed:
                        try:
                            with STATE.write_store_lock:
                                if STATE.write_store is not None:
                                    STATE.write_store.conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                        except Exception:
                            pass

        lifetime.spawn("autofind-wal-checkpoint", checkpoint_loop)
        if open_browser:
            target = url.rstrip("/") + "/" + str(url_path).lstrip("/")
            lifetime.spawn("autofind-browser", _open_browser, (target,), .6)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nstopping")
    finally:
        server.server_close()


def _idle_name_cache_seconds() -> int:
    try:
        seconds = int(os.environ.get("AUTOFIND_NAME_CACHE_IDLE_SECONDS", "0"))
    except ValueError:
        return 0
    return seconds if 5 <= seconds <= 3600 else 0


def _expire_idle_name_cache(seconds: int) -> bool:
    """Only a quiescent server may release its rebuildable name-cache ownership."""
    from .nameindex import NAME_CACHE

    with _INDEX_ACCESS_LOCK, _SEAL_LOCK:
        if _active_index_accesses or _seal_reserved or _SEAL["working"] or STATE.job.running:
            return False
        return NAME_CACHE.expire_idle_mapped(seconds)


def _idle_name_cache_loop(lifetime: ServerLifetime, seconds: int) -> None:
    poll_seconds = min(seconds, max(5, seconds // 3))
    while not lifetime.stop.wait(poll_seconds):
        _expire_idle_name_cache(seconds)


def _prewarm(db_path: Path, config: IndexConfig) -> None:
    with _index_access() as allowed:
        if not allowed:
            STATE.ready.update({"ready": True, "stage": "ready", "at": time.time()})
            if STATE.deferred_warm is not None:
                STATE.deferred_warm.finish_startup(None)
            return
        _prewarm_index(db_path, config)


def _activate_deferred_rank_cache() -> None:
    state = STATE
    policy = getattr(state, "deferred_warm", None)
    lifetime = _active_lifetime
    if policy is not None and lifetime is not None:
        policy.activate(state, lifetime.stop.is_set, _warm_rank_caches)


def _warm_rank_caches(store) -> None:
    """Existing speculative rank warm-up, without startup migration or readiness."""
    try:
        if store.vector_backend == "pack":
            pack = store.pack()
            if pack is not None:
                pack.search(np.zeros(store.dim, dtype=np.float32), 1)
        else:
            store.packed_index()
        try:
            from .nameindex import load as load_nameindex
            load_nameindex(store).search("a", 1)
        except Exception:
            pass
        try:
            store.inram_bm25(wait=0)
        except Exception:
            pass
    finally:
        store.release_pack()


def _prewarm_index(db_path: Path, config: IndexConfig) -> None:
    """Touch the vector store before the first user query.

    With the pack backend this is an mmap plus one warm-up scan, not a 2.6 s
    matrix build: the point is to fault the pages in on a background thread
    instead of on the first keystroke. The Store then stays open for the life
    of the server: every UI request opens a short-lived Store, and without one
    live reader the pack cache would unmap the matrix between requests and the
    next query would fault the pages in again.
    """
    started = time.perf_counter()
    backfill_symbols_needed = True
    store = None
    retained = False
    proof = None
    policy = STATE.deferred_warm
    STATE.ready["stage"] = "vectors"
    try:
        embedder = get_embedder("auto", config.model_dir)
        store = Store(db_path, embedder.name, embedder.dim, readonly=True,
                      cache=STATE.cache, vector_backend=config.vector_backend)
        if policy is not None:
            from .deferred_prewarm import prove_reopenable
            proof = prove_reopenable(store)
        if proof is None:
            _warm_rank_caches(store)
        else:
            store.release_pack()
        STATE.reader = store  # resident reader retired with the owning server
        retained = True
        try:
            backfill_symbols_needed = not bool(store.get_meta("symbols_backfilled"))
        except Exception:
            pass  # preserve the legacy backfill attempt if metadata is unreadable
    except Exception as exc:
        STATE.ready["error"] = str(exc)[:MAX_TEXT_FIELD_CHARS]
    finally:
        if store is not None and not retained:
            store.close()
        STATE.ready["stage"] = "ready"
        STATE.ready["warm_ms"] = None if proof is not None and retained else round(
            (time.perf_counter() - started) * 1000.0, 1)
        STATE.ready["at"] = time.time()
        if policy is not None:
            policy.finish_startup(proof if retained else None)
        STATE.ready["ready"] = True

    # After STATE.ready, not before: the window opens on time and this runs behind it.
    # An index built before the `symbols` table existed would otherwise answer
    # `sym:` with nothing until the next re-index, which looks like a broken
    # feature rather than a migration that has not run yet.
    if backfill_symbols_needed:
        _backfill_symbols(db_path, config)


def _backfill_symbols(db_path: Path, config: IndexConfig) -> None:
    from .indexer import backfill_symbols

    try:
        embedder = get_embedder("auto", config.model_dir)
        store = Store(
            db_path, embedder.name, embedder.dim,
            readonly=False, vector_backend=config.vector_backend,
        )
        try:
            if store.get_meta("symbols_backfilled"):
                return
            backfill_symbols(store)
            store.commit()
        finally:
            store.close()
    except Exception:
        pass  # a migration must never be the reason the app does not open


def _open_browser(url: str) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(url)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", url])
        else:
            subprocess.Popen(["xdg-open", url])
    except OSError:
        pass
