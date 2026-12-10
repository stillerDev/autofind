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
import fnmatch
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import replace
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, quote, unquote, urlparse

import numpy as np

from . import (
    DEFAULT_PORT,  # one definition in core/__init__.py, re-exported
    autostart,
)
from . import vault as vault_mod
from .__version__ import __version__ as _APP_VERSION
from .appstate import AppState
from .config import (
    MAX_FILE_BYTES,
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
    rules_for_roots,
    save_index_rules,
    save_privacy_prefs,
)
from .connect import token as mcp_token
from .custom_types import coerce_types, find_type, read_types, save_types
from .embed import get_embedder, get_visual_embedder
from .filevec import from_bits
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
from .privacy import describe as describe_privacy
from .privacy import indexed_sensitive, purge_indexed
from .query import Range, understand
from .scanner import dedupe_roots
from .search import search_page, similar_images, visual_text_search
from .store import Store, VectorCache

# Paranoid-mode job state: one (un)seal at a time, polled by /api/seal.
_SEAL: dict = {"working": False, "action": None, "done": 0, "total": 0,
              "stage": "", "error": None}
_SEAL_LOCK = threading.Lock()

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
# bind may fall back to a nearby free port; callers must use
# server.server_address[1], never the DEFAULT_PORT constant.
MCP_LOCK = threading.Lock()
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
SCREENSHOT_MASKS = (
    "*screenshot*", "*screen shot*", "*snip*", "*снимок*", "*скрин*",
)


def _looks_like_screenshot(name: str) -> bool:
    base = name.replace("_", " ").lower()
    return any(fnmatch.fnmatchcase(base, mask) for mask in SCREENSHOT_MASKS)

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
# Last backup written through the UI, so /api/backup can report a destination
# outside the home/Desktop even though the server never scans arbitrary drives.
BACKUP_LAST_FILE = "backup-last.json"


class IndexJob:
    """One indexing run at a time, with progress the UI can poll."""

    def __init__(self) -> None:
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
        elapsed = (self.finished_at or time.time()) - self.started_at if self.started_at else 0.0
        return {
            "running": self.running,
            "position": self.position,
            "total": self.total,
            "status": self.status,
            "path": self.path,
            "elapsed": round(elapsed, 1),
            "result": self.result,
            "error": self.error,
        }

    def start(self, roots: list[str], config: IndexConfig, db_path: Path, prune: bool) -> bool:
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.position = 0
            self.total = 0
            self.status = "starting"
            self.path = ""
            self.started_at = time.time()
            self.finished_at = 0.0
            self.result = None
            self.error = None
            self.thread = threading.Thread(
                target=self._run, args=(roots, config, db_path, prune), daemon=True
            )
            self.thread.start()
            return True

    def _run(self, roots: list[str], config: IndexConfig, db_path: Path, prune: bool) -> None:
        store = None
        try:
            embedder = get_embedder("auto", config.model_dir)
            visual = get_visual_embedder(config.model_dir)
            store = Store(db_path, embedder.name, embedder.dim)

            def progress(position: int, total: int, status: str, path: str) -> None:
                self.position = position
                self.total = total
                self.status = status
                self.path = path

            from .indexer import run_index

            stats = run_index(
                roots, config, store, embedder, visual, prune=prune, progress=progress,
                # Started from the window, so the window keeps its cores: the
                # extractors run below normal and the pool leaves headroom.
                # `autofind index` from a terminal stays at full speed.
                interactive=True,
            )
            self.result = stats.as_dict()
            STATE.log.write(
                f"index finished in {stats.seconds:.1f}s: "
                f"{stats.indexed} indexed, {stats.skipped} skipped, {stats.pruned} pruned"
            )
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            STATE.log.write(f"index failed: {self.error}", level="error")
        finally:
            if store is not None:
                store.close()
            # STATE.search_cache is keyed by the query string only. Without this the
            # same query keeps returning pre-index hits until some unrelated
            # write happens to clear it.
            clear_search_cache()
            self.running = False
            self.finished_at = time.time()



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

    def acquire(self, factory) -> Store:
        """Lend at most `_limit` Stores; extra callers wait for a release.

        The old version popped from `_free` or called `factory()` unconditionally,
        so 100 concurrent searches opened 100 connections/mmaps despite the
        "Four connections is plenty" comment. The budget counts live loans,
        whether the Store came from the pool or was just created.
        """
        with self._cond:
            while self._in_use >= self._limit:
                self._cond.wait()
            if self._free:
                store = self._free.pop()
            else:
                # Created under the lock so a failed factory cannot hand out a
                # permit or push the live count past the limit.
                store = factory()
            self._in_use += 1
            return store

    def release(self, store: Store) -> None:
        with self._cond:
            self._in_use -= 1
            keep = len(self._free) < self._limit
            if keep:
                self._free.append(store)
            self._cond.notify()
        if not keep:
            store.close()

    def close_all(self) -> None:
        with self._cond:
            stores, self._free = self._free, []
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


def evict_caches(reason: str) -> None:
    """Drop every rebuildable cache. Costs seconds on the next query, frees MB now."""
    STATE.cache.clear()
    NAME_CACHE.clear()
    clear_search_cache()
    with STATE.dup_lock:
        STATE.dup_cache.clear()
    STATE.read_stores.close_all()
    close_write_store()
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
    if not STATE.soft_limit.exceeded() or STATE.job.running:
        return
    try:
        evict_caches(f"rss over {STATE.soft_limit.limit_mb:.0f} MB")
    except Exception:
        pass  # a failed eviction must not fail the request that follows
# What the boot screen polls. The server answers requests from the first
# millisecond, but "ready" means the vector pack has been faulted in — that is
# the difference between a window that opens and a window that can search.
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
STATE = AppState(
    job=IndexJob(),
    job_lock=threading.Lock(),
    watcher=None,
    watch_lock=threading.Lock(),
    cache=VectorCache(),
    read_stores=_ReadStores(),
    soft_limit=SoftLimit(),
    log=Logger(default_home() / "autofind.log"),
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

# Routes that answer before any token check. `/api/health` is a liveness
# probe with no index data; everything else needs the token once the caller
# looks like a browser.
TOKEN_EXEMPT_ROUTES = frozenset({"/api/health", "/mcp"})
# Side-effect routes that are POST-only. Kept as a constant so the GET
# dispatcher never mentions them: a GET is a no-cors request any page can
# issue with an image tag, and these routes open an executable.
POST_ONLY_ROUTES = frozenset({"/api/open", "/api/reveal"})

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
    # Opening a file is a side effect: a GET would be a no-cors <img src> any
    # page can aim at this port. Answer 405 with Allow instead of running it.
    "/api/open": ("_post_only", "none"),
    "/api/reveal": ("_post_only", "none"),
}

POST_ROUTES: dict[str, tuple[str, str]] = {
    "/api/open": ("_post_open", "payload"),
    "/api/reveal": ("_post_reveal", "payload"),
    "/api/index": ("_post_index", "payload"),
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
    return secrets.compare_digest(value.strip(), expected)


def _trash_path(path: Path) -> None:
    """Move a file to the recycle bin on Windows; unlink it elsewhere.

    A screenshot you delete by mistake is still recoverable where the OS has a
    recycle bin, which is the whole point of putting a bin icon on the button.
    """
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
    try:
        conn = sqlite3.connect(f"file:{quote(str(db_path))}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = 'sealed'").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return bool(row) and row[0] == "1"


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
        parsed_host = urlparse(f"//{raw_host}")
        host = parsed_host.hostname or ""
        if host not in ALLOWED_HOSTS:
            return False
        try:
            host_port = parsed_host.port
        except ValueError:  # malformed "host:port"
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
            parsed_origin = urlparse(origin)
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
        return hmac.compare_digest(supplied, STATE.session_token)

    def _api_gate(self, route: str) -> bool:
        """One gate for every /api and /mcp request. True means "carry on"."""
        if self._cross_site():
            self._error("cross-site request refused", 403)
            return False
        if route in TOKEN_EXEMPT_ROUTES:
            return True
        if self._browser_request() and not self._token_ok():
            self._error("missing or stale session token — reload the page", 403)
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

    def do_GET(self) -> None:
        _maybe_evict()
        # One handler instance serves several keep-alive requests; reset the
        # "response sent" flag so the error path cannot double-send.
        self._replied = False
        if not self._host_ok():
            self._error("bad host", 403)
            return
        parsed = urlparse(self.path)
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
        if argument == "query":
            handler(query)
        else:
            handler()

    # ------------------------------------------------------- GET adapters

    def _post_only(self) -> None:
        self._json({"error": "use POST"}, 405, {"Allow": "POST"})

    def _progress(self) -> None:
        self._json(STATE.job.snapshot())

    def _ready(self) -> None:
        self._json({
            **STATE.ready,
            "uptime_ms": round((time.time() - STATE.ready["started"]) * 1000.0, 1),
        })

    def _ocr_report(self) -> None:
        from .ocr import engine_report

        self._json(engine_report(self.config.ocr_languages))

    def _log(self, query: dict) -> None:
        lines = _int_param(query, "lines", 200, 1, 1000)
        self._json({"lines": _tail_lines(STATE.log.path, lines)})

    def _watch_get(self) -> None:
        self._json(STATE.watcher.state.as_dict() if STATE.watcher else {"running": False})

    def _pins_get(self) -> None:
        self._json({"pins": self._pins()})

    def _saved_get(self) -> None:
        self._json({"saved": self._saved()})

    def _aliases_get(self) -> None:
        self._json({"aliases": self._aliases()})

    def _autostart_get(self) -> None:
        self._json(autostart.status())

    def _rules_get(self) -> None:
        self._json(read_index_rules(self.config.home))

    def _portable_get(self) -> None:
        self._json(portable_status(self.config.home))

    def _dup_groups(self, store: Store, mode: str) -> list[dict]:
        """Groups for one mode, memoised until the index file changes."""
        key = (str(self.db_path), mode, store.index_stamp())
        with STATE.dup_lock:
            cached = STATE.dup_cache.get(key)
        if cached is not None:
            return cached
        if mode == "docs":
            groups = store.duplicate_documents()
        else:
            groups = store.duplicate_images()
        with STATE.dup_lock:
            if len(STATE.dup_cache) >= DUP_CACHE_SIZE:
                STATE.dup_cache.clear()
            STATE.dup_cache[key] = groups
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
        store = self._store()
        try:
            self._json({"mode": mode, "groups": self._dup_groups(store, mode)})
        finally:
            store.close()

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
            store = self._store()
            try:
                if mode == "docs":
                    key = (str(self.db_path), mode, store.index_stamp())
                    with STATE.dup_lock:
                        cached = STATE.dup_cache.get(key)
                    if cached is not None:
                        self._dup_event({"type": "progress", "done": 1, "total": 1})
                        groups = cached
                    else:
                        groups = store.duplicate_documents(progress=self._dup_progress)
                        with STATE.dup_lock:
                            if len(STATE.dup_cache) >= DUP_CACHE_SIZE:
                                STATE.dup_cache.clear()
                            STATE.dup_cache[key] = groups
                else:
                    groups = self._dup_groups(store, mode)
                self._dup_event({"type": "done", "mode": mode, "groups": groups})
            finally:
                store.close()
        except ConnectionError:  # the client closed the drawer mid-scan
            return
        except Exception as exc:  # headers are gone; report in-band
            try:
                self._dup_event({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
            except ConnectionError:
                pass

    # ------------------------------------------------------- tags / collections

    def _tags(self) -> None:
        store = self._store()
        try:
            self._json({"tags": store.all_tags()})
        finally:
            store.close()

    def _notes(self, query: dict) -> None:
        """Notes on the hits of a page, or every note when no ids are given.

        The original shape (`{"notes": {id: text}}`) stays untouched for
        `?ids=...` callers. Without ids the drawer gets a bounded, most-recent
        list with the file attached — the read side of notes CRUD.
        """
        raw = query.get("ids") or []
        limit = _int_param(query, "limit", 100, 1, 500)
        store = self._store()
        try:
            if raw:
                try:
                    ids = sorted({int(item) for item in raw})
                except (TypeError, ValueError):
                    self._error("ids must be integers")
                    return
                self._json({"notes": store.notes_for(ids)})
                return
            rows = store.conn.execute(
                "SELECT n.file_id, n.text, n.added_at, f.path, f.name "
                "FROM notes n LEFT JOIN files f ON f.id = n.file_id "
                "ORDER BY n.added_at DESC LIMIT ?", (limit,)
            ).fetchall()
            self._json({"notes": [
                {
                    "file_id": int(row["file_id"]),
                    "text": _json_text(row["text"]),
                    "added_at": float(row["added_at"] or 0.0),
                    "path": row["path"] or "",
                    "name": row["name"] or "",
                }
                for row in rows
            ]})
        finally:
            store.close()

    def _reindex_one(self, payload: dict) -> None:
        """Re-read exactly one file: the right-click fix for a stale row."""
        raw_id = payload.get("id")
        try:
            file_id = int(raw_id) if raw_id is not None else 0
        except (TypeError, ValueError):
            self._error("id required")
            return
        store = self._store(readonly=False)
        try:
            row = store.file_by_id(file_id)
            if row is None:
                self._error("no such file", 404)
                return
            path = Path(row["path"])
            if not path.exists():
                self._error("file is gone from disk", 410)
                return
            embedder = get_embedder("auto", self.config.model_dir)
            from .indexer import index_single
            count = index_single(store, embedder, path, self.config)
            store.commit()
        finally:
            store.close()
        clear_search_cache()
        self._json({"id": file_id, "chunks": count, "ok": True})

    def _index_screenshot(self, payload: dict) -> None:
        """Index a screenshot saved by the shell's Ctrl+Alt+S hotkey."""
        raw = payload.get("path")
        if not isinstance(raw, str) or not raw.strip():
            self._error("path required")
            return
        try:
            path = Path(raw).resolve()
            shots = (self.config.home / "screenshots").resolve()
            path.relative_to(shots)  # never index an arbitrary path from a POST
            size = path.stat().st_size
        except (OSError, ValueError):
            self._error("path must be a file inside the screenshots folder")
            return
        if size > MAX_FILE_BYTES:
            self._error("screenshot is too large", 413)
            return
        if STATE.job.running:
            self._error("indexing is already running", 409)
            return
        embedder = get_embedder("auto", self.config.model_dir)
        from .indexer import index_single

        count = self._write(lambda store: index_single(store, embedder, path, self.config))
        self._json({"path": str(path), "chunks": count, "ok": True})

    def _set_note(self, payload: dict) -> None:
        raw_id = payload.get("id")
        try:
            file_id = int(raw_id) if raw_id is not None else 0
        except (TypeError, ValueError):
            self._error("id required")
            return
        text = payload.get("text")
        self._write(lambda store: store.set_note(file_id, text))
        self._json({"id": file_id, "ok": True})

    def _tag_colors(self) -> None:
        store = self._store()
        try:
            self._json({"colors": store.tag_colors()})
        finally:
            store.close()

    def _set_tag_color(self, payload: dict) -> None:
        tag = " ".join(str(payload.get("tag") or "").split())[:64]
        if not tag:
            self._error("tag required")
            return
        color = payload.get("color")
        self._write(lambda store: store.set_tag_color(tag, color))
        self._json({"tag": tag, "color": color, "ok": True})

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
        count = self._write(lambda store: store.set_tags(ids, tag, bool(on)))
        self._json({"tag": tag, "on": bool(on), "changed": count, "ids": ids})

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
            created = self._write(lambda store: store.create_collection(name))
            self._json({"id": created, "name": name, "collections": self._collection_list()})
            return

        try:
            collection_id = int(payload.get("id") or 0)
        except (TypeError, ValueError):
            collection_id = 0
        if not collection_id:
            self._error("id required")
            return

        if action == "rename":
            name = " ".join(str(payload.get("name") or "").split())[:96]
            if not name:
                self._error("name required")
                return
            self._write(lambda store: store.rename_collection(collection_id, name))
        elif action == "drop":
            self._write(lambda store: store.drop_collection(collection_id))
        elif action == "add":
            if not ids:
                self._error("ids required")
                return
            self._write(lambda store: store.add_to_collection(collection_id, ids))
        elif action == "remove":
            if not ids:
                self._error("ids required")
                return
            self._write(lambda store: store.remove_from_collection(collection_id, ids))
        else:
            self._error("unknown action")
            return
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
        hotkeys = save_hotkeys(self.config.home, coerce_hotkeys(payload.get("hotkeys")))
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
                    "SELECT COUNT(*) FROM (SELECT 1 FROM tags GROUP BY lower(tag))"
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
            parsed.kinds |= set(kinds)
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
            parsed.modified = Range(since_ts, None)

        embedder = get_embedder("auto", self.config.model_dir)
        store = STATE.read_stores.acquire(self._store)
        started = time.perf_counter()
        suggestion = None
        try:
            # The dictionary is expanded before parsing, so `cv` reaches the
            # parser as `резюме` and every filter the UI added stays intact.
            expanded, applied = expand_aliases(store, text)
            if applied:
                parsed = understand(expanded)
                if kinds:
                    parsed.kinds |= set(kinds)
                if masks:
                    parsed.masks = list(masks)
                if folder:
                    parsed.in_paths.append(folder)
                if since_ts is not None:
                    parsed.modified = Range(since_ts, None)
            page = search_page(
                store, embedder, expanded, limit=page_limit, offset=offset, sort=sort,
                parsed=parsed, usage=store.usage_map(), applied=applied,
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
        }

    def _autofind_compare_search(self, query: dict) -> None:
        self._search(query, comparison=True)

    def _search(self, query: dict, *, comparison: bool = False) -> None:
        cache_key = ("compare:" if comparison else "") + json.dumps(
            query, sort_keys=True, default=str
        )
        with STATE.search_lock:
            cached = STATE.search_cache.get(cache_key)
        if cached is not None:
            self._send(200, cached)
            return
        text = (query.get("q") or [""])[0].strip()
        # The boot warm-up replays searches on behalf of the app; those must
        # not appear in the user's own recent-search history.
        warmup = (query.get("warmup") or [""])[0] in ("1", "true", "True")
        if text and len(text) > 2 and not warmup and not comparison:
            try:
                # recent searches are a write; on a read-only connection the
                # table would silently stay empty forever
                self._write(lambda store: store.save_search_query(text), invalidate=False)
            except Exception:
                pass
        if comparison:
            result = self._run_search(query, visual=False, comparison=True)
            page = result["page"]
            payload = {
                "ms": round(result["elapsed"], 1),
                "total": page.total if page else 0,
                "approx": page.approx if page else False,
                "hits": [
                    {"path": hit.path, "name": hit.name, "snippet": hit.snippet}
                    for hit in (page.hits if page else [])
                ],
            }
            self._send_search_result(cache_key, payload)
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
        page = result["page"]
        tags = result["tags"]
        payload = {
                "query": text,
                "ms": round(result["elapsed"], 1),
                "total": page.total,
                "approx": page.approx,
                "offset": page.offset,
                "next_offset": page.next_offset,
                "sort": page.sort,
                "mode": page.mode,
                "chips": page.chips,
                "hints": page.hints,
                "suggestion": result.get("suggestion"),
                "translated": bool(result["translation"]["translated"]),
                "translation": result["translation"],
                "facets": page.facets,
                "groups": page.groups,
                "collapsed": page.collapsed,
                "hits": [
                    {
                        "file_id": hit.file_id,
                        "path": hit.path,
                        "name": hit.name,
                        "kind": hit.kind,
                        "score": hit.score,
                        "snippet": hit.snippet,
                        "channels": list(hit.channels),
                        "mtime": hit.mtime,
                        "size": hit.size,
                        "is_image": hit.is_image,
                        "width": hit.width,
                        "height": hit.height,
                        "group_size": hit.group_size,
                        "group_reason": hit.group_reason,
                        "group_members": list(hit.group_members),
                        "pinned": hit.pinned,
                        "symbol": hit.symbol,
                        "opens": hit.opens,
                        "last_open": hit.last_open,
                        "tags": tags.get(hit.file_id, []),
                        "thumb": _thumb_url(hit.file_id) if hit.is_image else None,
                    }
                    for hit in page.hits
                ],
                "images": [
                    {
                        "file_id": image.file_id,
                        "path": image.path,
                        "name": image.name,
                        "score": image.score,
                        "thumb": _thumb_url(image.file_id),
                    }
                    for image in result["images"]
                ],
        }
        self._send_search_result(cache_key, payload)

    def _send_search_result(self, cache_key: str, payload: dict) -> None:
        blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with STATE.search_lock:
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
                    time.strftime("%Y-%m-%d %H:%M", time.localtime(hit.mtime)),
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
        from .ocr import engine_report

        text_embedder = get_embedder("auto", self.config.model_dir)
        visual = get_visual_embedder(self.config.model_dir)
        self._json(
            {
                "text_embedder": text_embedder.name,
                "visual_embedder": visual.name,
                "visual_supports_text": bool(getattr(visual, "supports_text", False)),
                "ocr": engine_report(self.config.ocr_languages),
                "privacy": {"enabled": self.config.privacy, "patterns": len(describe_privacy()["sensitive_dirs"])},
                "watching": bool(STATE.watcher and STATE.watcher.state.running),
                "db": str(self.db_path),
                "default_roots": _default_roots(),
                "portable": portable_status(self.config.home)["portable"],
                "version": _APP_VERSION,
            }
        )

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
        """Report what a kensaku config would give us, without writing anything."""
        try:
            from . import migrate

            sources = migrate.find_sources()
        except Exception as exc:  # a broken foreign config must not break setup
            self._error(f"{type(exc).__name__}: {exc}", 500)
            return
        pins = {path for source in sources for path in source.pins}
        saved = [item for source in sources for item in source.saved]
        aliases = {key: value for source in sources for key, value in source.aliases.items()}
        self._json(
            {
                "found": bool(sources),
                "sources": [source.as_dict() for source in sources],
                "pins": len(pins),
                "saved": len(saved),
                "aliases": len(aliases),
            }
        )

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
        """Copy pins, saved searches and dictionary words from a kensaku install."""
        if STATE.job.running:
            self._error("indexing is running; try again when it finishes", 409)
            return
        try:
            from . import migrate

            sources = migrate.find_sources()
        except Exception as exc:
            self._error(f"{type(exc).__name__}: {exc}", 500)
            return
        if not sources:
            self._json({"found": False, "pins": 0, "saved": 0, "aliases": 0, "missing": []})
            return
        embedder = get_embedder("auto", self.config.model_dir)
        store = Store(
            self.db_path, embedder.name, embedder.dim,
            readonly=False, vector_backend=self.config.vector_backend,
        )
        try:
            report = migrate.apply(store, sources, write=True)
        finally:
            store.close()
        clear_search_cache()
        missing = report.get("missing") or []
        self._json({
            "found": True,
            **report,
            "missing_count": len(missing),
            # A six-thousand-file config must not send a six-thousand-line list
            # into the setup screen; the count is the useful part.
            "missing": missing[:20],
        })

    def _onboarding_done(self) -> None:
        mark_onboarding_done(self.config.home)
        self._json({"done": True})

    def _onboarding_reset(self) -> None:
        reset_onboarding(self.config.home)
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
        store = self._store()
        try:
            rows = store.pinned_rows()
        finally:
            store.close()
        return [
            {
                "file_id": int(row["id"]),
                "path": row["path"],
                "name": row["name"],
                "kind": row["kind"],
                "size": int(row["size"] or 0),
                "mtime": float(row["mtime"] or 0.0),
                "added_at": float(row["added_at"] or 0.0),
                "is_image": row["kind"] == "image",
                "thumb": _thumb_url(row["id"]) if row["kind"] == "image" else None,
            }
            for row in rows
        ]

    def _saved(self) -> list[dict]:
        store = self._store()
        try:
            rows = store.saved_searches()
        finally:
            store.close()
        return [
            {
                "id": int(row["id"]),
                "query": row["query"],
                "label": row["label"] or row["query"],
                "created": float(row["created"] or 0.0),
                "used": int(row["used"] or 0),
                "last_used": float(row["last_used"] or 0.0),
            }
            for row in rows
        ]

    def _aliases(self) -> list[dict]:
        store = self._store()
        try:
            table = store.aliases()
        finally:
            store.close()
        return [{"alias": alias, "expand": expand} for alias, expand in sorted(table.items())]

    def _types(self) -> None:
        self._json(
            {"types": [item.as_dict() for item in read_types(self.config.home)]}
        )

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
        save_types(self.config.home, catalog)
        self._json({"types": [item.as_dict() for item in catalog]})

    def _ocr_boxes(self, query: dict) -> None:
        """Return OCR bounding boxes that match the search term for a given
        screenshot. The frontend overlays these as highlight boxes on the
        thumbnail image — the same visual kensaku gives."""
        # No lower clamp here: an absent id must not silently become file 1.
        file_id = _int_param(query, "id", 0)
        if file_id < 1:
            self._error("id required")
            return
        q = (query.get("q") or [""])[0].lower()
        store = self._store()
        try:
            # Callers hold a file id from /api/search or /api/preview. images.id
            # is a separate primary key, so looking the row up by it returns
            # nothing for every real screenshot and the overlay stays empty.
            row = store.conn.execute(
                "SELECT i.ocr_boxes, i.width, i.height FROM images i WHERE i.file_id = ?",
                (file_id,)
            ).fetchone()
        finally:
            store.close()
        if not row:
            self._json({"boxes": [], "width": 0, "height": 0})
            return
        if not row["ocr_boxes"]:
            self._json({"boxes": [], "width": row["width"], "height": row["height"]})
            return
        import json as _json
        try:
            boxes = _json.loads(store._unseal_text(row["ocr_boxes"]))
        except (ValueError, TypeError):
            self._json({"boxes": [], "width": row["width"], "height": row["height"]})
            return
        matching = []
        for box in boxes:
            if q and q in box.get("text", "").lower():
                matching.append(box)
        self._json({
            "boxes": matching if q else boxes,
            "width": row["width"],
            "height": row["height"],
        })

    def _thumb(self, query: dict) -> None:
        file_id = _int_param(query, "id", 0, 0)
        store = self._store()
        try:
            data = store.thumb(file_id)
        finally:
            store.close()
        if not data:
            self._error("no thumbnail", 404)
            return
        self._send(200, data, "image/jpeg")

    def _images(self, query: dict) -> None:
        limit = _int_param(query, "limit", 60, 1, 200)
        offset = _int_param(query, "offset", 0, 0)
        store = self._store()
        try:
            rows = store.image_rows(limit, offset)
        finally:
            store.close()
        self._json(
            {
                "images": [
                    {
                        "file_id": row["file_id"],
                        "path": row["path"],
                        "name": row["path"].rsplit("\\", 1)[-1].rsplit("/", 1)[-1],
                        "width": row["width"],
                        "height": row["height"],
                        "thumb": _thumb_url(row["file_id"]),
                        "ocr": _json_text(row["ocr_text"])[:180],
                    }
                    for row in rows
                    if row["file_id"] is not None
                ]
            }
        )

    def _similar(self, query: dict) -> None:
        file_id = _int_param(query, "id", 0, 0)
        visual = get_visual_embedder(self.config.model_dir)
        store = self._store()
        try:
            hits = similar_images(store, visual, file_id, limit=12)
        finally:
            store.close()
        self._json(
            {
                "images": [
                    {
                        "file_id": hit.file_id,
                        "path": hit.path,
                        "name": hit.name,
                        "score": hit.score,
                        "thumb": _thumb_url(hit.file_id),
                    }
                    for hit in hits
                ]
            }
        )

    def _health(self) -> None:
        """Liveness for scripts and monitors: uptime, version, index freshness."""
        store = self._store()
        try:
            files = int(store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
            newest = store.conn.execute(
                "SELECT MAX(indexed_at) FROM files").fetchone()[0]
        finally:
            store.close()
        self._json({
            "ok": True,
            "version": _APP_VERSION,
            "uptime_s": round(time.time() - SERVER_STARTED, 1),
            "files": files,
            "last_index_age_s": round(time.time() - newest, 1) if newest else None,
            "working": STATE.job.running,
        })

    def _self_test(self) -> None:
        store = self._store()
        try:
            report = store.self_test()
        finally:
            store.close()
        self._json(report)

    def _seal_status(self) -> None:
        """Paranoid-mode state plus live progress of a running (un)seal."""
        vault_ok = vault_mod.is_enabled(self.config.home)
        # The worker updates _SEAL under this lock; reading the live dict field
        # by field can mix values from two different progress ticks.
        with _SEAL_LOCK:
            seal = dict(_SEAL)
        payload = {
            "sealed": store_sealed(str(self.db_path)),
            "key_present": vault_ok,
            "working": seal["working"],
            "action": seal["action"],
            "done": seal["done"],
            "total": seal["total"],
            "stage": seal["stage"],
            "error": seal["error"],
        }
        self._json(payload)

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
        # A seal rewrites blobs and VACUUMs; stale cache entries and open
        # read/write handles would either show pre-seal data or lock the file.
        evict_caches("seal")
        with _SEAL_LOCK:
            if _SEAL["working"]:
                self._json({"working": True, "action": _SEAL["action"]}, 409)
                return
            _SEAL.update({
                "working": True, "action": action, "done": 0, "total": 0,
                "stage": "", "error": None,
            })

        def _worker(db_path=self.db_path, config=self.config, action=action) -> None:
            store = None
            try:
                vault_mod.load(config.home)
                embedder = get_embedder("auto", config.model_dir)
                store = Store(db_path, embedder.name, embedder.dim, readonly=False,
                              vector_backend=config.vector_backend)

                def _progress(done, total, stage) -> None:
                    with _SEAL_LOCK:
                        _SEAL["done"], _SEAL["total"], _SEAL["stage"] = done, total, stage

                if action == "on":
                    store.seal_index(progress=_progress)
                else:
                    store.unseal_index(progress=_progress)
            except Exception as exc:
                with _SEAL_LOCK:
                    _SEAL["error"] = str(exc)
            finally:
                if store is not None:
                    try:
                        store.close()
                    except Exception:
                        pass
                with _SEAL_LOCK:
                    _SEAL["working"] = False

        threading.Thread(target=_worker, daemon=True, name="af-seal").start()
        self._json({"working": True, "action": action}, 202)

    def _privacy(self) -> None:
        store = self._store()
        try:
            found = indexed_sensitive(
                store, limit=50, categories=self.config.privacy_categories
            )
        finally:
            store.close()
        active = self.config.privacy_categories
        catalog = describe_privacy()["categories"]
        self._json(
            {
                "enabled": self.config.privacy,
                "patterns": len(describe_privacy()["sensitive_dirs"]),
                "count": len(found),
                "files": found,
                "categories": [
                    {"id": item["id"], "enabled": item["id"] in active}
                    for item in catalog
                ],
            }
        )

    def _screen(self, query: dict) -> None:
        """Screen memory: status, search and guaranteed erase (plan 1.6).

        Every answer is local. `erase` destroys the key first, then the
        ciphertext, so a concurrent reader can never observe a usable key
        with a partially deleted store.
        """
        from .screen_memory import ScreenMemory

        action = (query.get("action") or ["status"])[0]
        # A status poll must never resurrect a key that `erase` destroyed.
        memory = ScreenMemory(self.config.home, create=action in ("search", "recent"))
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
        if isinstance(payload.get("enabled"), bool):
            self.config.privacy = payload["enabled"]
        if isinstance(payload.get("categories"), list):
            known = {item["id"] for item in describe_privacy()["categories"]}
            self.config.privacy_categories = frozenset(
                name for name in (str(item) for item in payload["categories"])
                if name in known
            )
        save_privacy_prefs(self.config)
        self._privacy()

    # -------------------------------------------------- settings / status views

    def _vault_status(self) -> None:
        """Read-only vault state. Never returns key bytes or a passphrase."""
        home = self.config.home
        mode = vault_mod.key_mode(home)
        key = vault_mod.key_path(home)
        payload = {
            "mode": mode,
            "present": bool(mode),
            "key": str(key),
            "loaded": vault_mod.current() is not None,
            "passphrase_env": bool(os.environ.get(vault_mod.PASSPHRASE_ENV)),
            "sealed": store_sealed(str(self.db_path)),
            "kdf": None,
        }
        if mode == "passphrase":
            # The header is a compact JSON object before the space; read a
            # bounded prefix so a damaged/oversized key file cannot stall GET.
            try:
                with open(key, "rb") as handle:
                    head = handle.read(256)
                raw_header = head[len(vault_mod.KEY_MAGIC_V2):].partition(b" ")[0]
                payload["kdf"] = json.loads(raw_header.decode("utf-8")).get("kdf")
            except (OSError, ValueError, UnicodeDecodeError):
                pass
        self._json(payload)

    def _set_vault(self, payload: dict) -> None:
        """Enable the portable passphrase vault, if the vault API allows it."""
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
        """Index presence and the bounded set of local backup archives."""
        from .cli import _default_backup_dir

        db = Path(self.db_path)
        try:
            size = db.stat().st_size if db.is_file() else 0
        except OSError:
            size = 0
        seen: set[str] = set()
        archives: list[dict] = []
        for folder in (self.config.home, _default_backup_dir()):
            try:
                candidates = sorted(
                    folder.glob("autofind-backup-*.zip"),
                    key=lambda path: path.stat().st_mtime, reverse=True,
                )[:20]
            except OSError:
                continue
            for path in candidates:
                resolved = str(path.resolve())
                if resolved in seen:
                    continue
                seen.add(resolved)
                try:
                    stat = path.stat()
                except OSError:
                    continue
                archives.append({
                    "name": path.name,
                    "path": str(path),
                    "bytes": stat.st_size,
                    "mtime": stat.st_mtime,
                })
        last = None
        try:
            pointer = json.loads(
                (self.config.home / BACKUP_LAST_FILE).read_text(encoding="utf-8")
            )
            if isinstance(pointer, dict) and Path(pointer.get("archive") or "").is_file():
                last = pointer
                if not any(item["path"] == last["archive"] for item in archives):
                    archives.insert(0, {
                        "name": Path(last["archive"]).name,
                        "path": last["archive"],
                        "bytes": Path(last["archive"]).stat().st_size,
                        "mtime": float(last.get("at") or 0.0),
                    })
        except (OSError, ValueError):
            pass
        archives.sort(key=lambda item: item["mtime"], reverse=True)
        self._json({
            "db": str(db),
            "exists": db.is_file(),
            "bytes": size,
            "home": str(self.config.home),
            "last": last,
            "archives": archives[:40],
        })

    def _run_backup(self, payload: dict) -> None:
        """Export the live index to a caller-chosen directory."""
        raw = payload.get("to") or payload.get("destination") or payload.get("to_dir")
        if not isinstance(raw, str) or not raw.strip():
            self._error("destination (to) required")
            return
        destination = Path(raw.strip()).expanduser()
        if not destination.is_absolute() or len(str(destination)) > MAX_PATH_CHARS:
            self._error("destination must be an absolute path")
            return
        try:
            if destination.exists() and not destination.is_dir():
                self._error("destination is not a directory")
                return
            destination.mkdir(parents=True, exist_ok=True)
            archive = destination / (
                f"autofind-backup-{time.strftime('%Y%m%d-%H%M%S')}"
                f"-{secrets.token_hex(2)}.zip"
            )
            from . import transfer

            manifest = transfer.export_index(self.db_path, archive)
            archive_size = archive.stat().st_size
        except (OSError, ValueError) as exc:
            self._error(f"{type(exc).__name__}: {exc}", 500)
            return
        try:
            pointer = self.config.home / BACKUP_LAST_FILE
            pointer.parent.mkdir(parents=True, exist_ok=True)
            pointer.write_text(json.dumps({
                "archive": str(archive), "bytes": archive_size, "at": time.time(),
            }), encoding="utf-8")
        except OSError:
            pass  # the archive exists; a missing pointer only hides a status hint
        self._json({
            "archive": str(archive),
            "bytes": archive_size,
            "entries": len(manifest.get("entries", {})),
            "files": manifest.get("files", 0),
            "chunks": manifest.get("chunks", 0),
            "sealed": bool(manifest.get("sealed")),
        })

    def _similar_files(self, query: dict) -> None:
        """Documents near one indexed file, via its stored file-level vector."""
        file_id = _int_param(query, "id", 0, 0)
        limit = _int_param(query, "limit", 12, 1, 50)
        if not file_id:
            self._error("id required")
            return
        store = self._store()
        try:
            row = store.conn.execute(
                "SELECT bits FROM file_vectors WHERE file_id = ? AND dim = ?",
                (file_id, store.dim),
            ).fetchone()
            if row is None:
                self._json({"file_id": file_id, "files": [], "reason": "no file vector"})
                return
            vector = from_bits(row["bits"], store.dim)
            neighbours = store.knn(vector, limit + 1)
            files: list[dict] = []
            for other_id, score in neighbours:
                other_id = int(other_id)
                if other_id == file_id:
                    continue
                info = store.file_by_id(other_id)
                if info is None:
                    continue
                files.append({
                    "file_id": other_id,
                    "path": info["path"],
                    "name": info["name"],
                    "kind": info["kind"],
                    "score": round(float(score), 4),
                    "thumb": _thumb_url(other_id) if info["kind"] == "image" else None,
                })
                if len(files) >= limit:
                    break
        finally:
            store.close()
        self._json({"file_id": file_id, "files": files})

    def _history(self, query: dict) -> None:
        """Recent searches joined with how often each query was used.

        The recent table holds the last ten distinct runs; repeats inside that
        window and saved-search counters are the two usage signals available
        without running a search per row.
        """
        limit = _int_param(query, "limit", 10, 1, 50)
        store = self._store()
        try:
            rows = store.conn.execute(
                "SELECT q, MAX(at) AS at, MAX(rowid) AS rid, COUNT(*) AS repeats "
                "FROM recent_searches GROUP BY q "
                "ORDER BY at DESC, rid DESC LIMIT ?", (limit,)
            ).fetchall()
            saved = {
                str(row["query"]): row
                for row in store.conn.execute(
                    "SELECT query, label, used, last_used FROM saved"
                ).fetchall()
            }
        except sqlite3.Error:
            rows, saved = [], {}
        finally:
            store.close()
        history = []
        for row in rows:
            text = str(row["q"])
            at = float(row["at"] or 0.0)
            entry = saved.get(text)
            used = int(row["repeats"]) + (int(entry["used"]) if entry else 0)
            history.append({
                "query": text,
                "at": at,
                "uses": used,
                "saved": bool(entry),
                "label": (entry["label"] or text) if entry else text,
                "last_used": float(entry["last_used"] or at) if entry else at,
            })
        self._json({"history": history})

    def _recent(self, query: dict) -> None:
        """Bounded recent-file feed for the minimal menu.

        A real open is the strongest recency signal; a file that was never
        opened still has its index timestamp. Both live in the index already,
        so this stays read-only and needs no second store. The quick filter
        chips narrow the feed (`kind`) and can flip the direction (`order`).
        """
        limit = _int_param(query, "limit", 20, 1, 60)
        kind_key = (query.get("kind") or [""])[0]
        ascending = (query.get("order") or [""])[0] == "asc"
        kinds = KIND_MAP.get(kind_key)
        want_screenshots = not kinds and kind_key == "screenshot"
        store = self._store()
        try:
            where = ""
            params: list = []
            if kinds:
                marks = ",".join("?" for _ in kinds)
                where = f" WHERE f.kind IN ({marks})"
                params = list(kinds)
            elif want_screenshots:
                where = " WHERE f.kind = 'image'"
            # Screenshots are name-matched in Python (see SCREENSHOT_MASKS), so
            # a wider page is fetched and trimmed after the filter.
            fetch = max(limit * 4, 60) if want_screenshots else limit
            rows = store.conn.execute(
                "SELECT f.id AS file_id, f.path, f.name, f.kind, f.size, f.mtime, "
                "COALESCE(NULLIF(u.last_open, 0), f.indexed_at, 0) AS seen_at "
                "FROM files f LEFT JOIN usage u ON u.file_id = f.id "
                f"{where} "
                f"ORDER BY seen_at {'ASC' if ascending else 'DESC'}, "
                f"f.id {'ASC' if ascending else 'DESC'} LIMIT ?",
                (*params, fetch),
            ).fetchall()
        finally:
            store.close()
        recent = []
        for row in rows:
            name = row["name"] or ""
            if want_screenshots and not _looks_like_screenshot(name):
                continue
            suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            recent.append({
                "file_id": int(row["file_id"]),
                "path": row["path"],
                "name": name,
                "kind": row["kind"],
                "size": int(row["size"] or 0),
                "mtime": float(row["mtime"] or 0.0),
                "seen_at": float(row["seen_at"] or 0.0),
                "ext": suffix[:12],
                "thumb": _thumb_url(row["file_id"]) if row["kind"] == "image" else None,
            })
            if len(recent) >= limit:
                break
        self._json({"recent": recent})

    def _rules(self) -> None:
        self._json(read_index_rules(self.config.home))

    def _set_rules(self, payload: dict) -> None:
        try:
            data = save_index_rules(self.config.home, payload)
        except (OSError, ValueError) as exc:
            self._error(f"{type(exc).__name__}: {exc}")
            return
        self._json(data)

    def _exclusions(self) -> None:
        self._json({"exclusions": read_index_rules(self.config.home)["exclusions"]})

    def _set_exclusions(self, payload: dict) -> None:
        raw = payload.get("exclusions")
        if raw is None:
            raw = payload.get("patterns")
        try:
            patterns = normalise_patterns(raw)
        except ValueError as exc:
            self._error(str(exc))
            return
        rules = read_index_rules(self.config.home)
        rules["exclusions"] = patterns
        try:
            saved = save_index_rules(self.config.home, rules)
        except (OSError, ValueError) as exc:
            self._error(f"{type(exc).__name__}: {exc}")
            return
        self._json({"exclusions": saved["exclusions"]})

    def _privacy_categories(self) -> None:
        active = self.config.privacy_categories
        self._json({
            "enabled": self.config.privacy,
            "available": [item["id"] for item in describe_privacy()["categories"]],
            "categories": [
                {"id": item["id"], "enabled": item["id"] in active}
                for item in describe_privacy()["categories"]
            ],
        })

    def _set_privacy_categories(self, payload: dict) -> None:
        raw = payload.get("categories")
        if not isinstance(raw, list):
            self._error("categories must be a list")
            return
        known = {item["id"] for item in describe_privacy()["categories"]}
        unknown = sorted({str(item) for item in raw if str(item) not in known})
        if unknown:
            self._error("unknown categories: " + ", ".join(unknown))
            return
        if isinstance(payload.get("enabled"), bool):
            self.config.privacy = payload["enabled"]
        self.config.privacy_categories = frozenset(str(item) for item in raw)
        save_privacy_prefs(self.config)
        self._privacy_categories()

    def _reindex_folder(self, payload: dict) -> None:
        if STATE.job.running:
            self._error("indexing is running; try again when it finishes", 409)
            return
        raw = payload.get("folders")
        if raw is None:
            single = payload.get("folder") or payload.get("path")
            raw = [single] if isinstance(single, str) else []
        if not isinstance(raw, list) or not raw or len(raw) > 50:
            self._error("folder or folders required (at most 50)")
            return
        roots: list[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                self._error("folders must be non-empty strings")
                return
            folder = Path(item.strip()).expanduser()
            if not folder.is_dir():
                self._error(f"not a folder: {item}", 400)
                return
            roots.append(str(folder))
        roots = dedupe_roots(roots)
        started = STATE.job.start(roots, self.config, self.db_path, bool(payload.get("prune")))
        self._json({"started": started, "roots": roots}, 202 if started else 409)

    def _drop_note(self, payload: dict) -> None:
        raw_id = payload.get("id")
        try:
            file_id = int(raw_id) if raw_id is not None else 0
        except (TypeError, ValueError):
            self._error("id required")
            return
        self._write(lambda store: store.set_note(file_id, None), invalidate=False)
        self._json({"id": file_id, "ok": True, "deleted": True})

    def _preview(self, query: dict) -> None:
        """Quick Look: the first chunks of a file, plus image geometry.

        The index already holds extracted text for every kind, so a PDF or DOCX
        preview costs one query instead of re-parsing the file. Images get their
        thumbnail and OCR text instead of a body.
        """
        file_id = _int_param(query, "id", 0, 0)
        limit = _int_param(query, "chars", 1600, 1, 8000)
        requested_query = (query.get("q") or [""])[0][:512]
        if requested_query:
            from .search import make_snippet
        store = self._store()
        try:
            row = store.file_by_id(file_id)
            if row is None:
                self._error("unknown file", 404)
                return
            image = store.image_by_file_id(file_id) if row["kind"] == "image" else None
            usage = store.conn.execute(
                "SELECT opens FROM usage WHERE file_id = ?", (file_id,)
            ).fetchone()
            try:
                full_text = store.file_text(file_id)
                if requested_query:
                    text = make_snippet(full_text, requested_query, window=limit)
                else:
                    text = full_text[:limit]
                text_truncated = len(full_text) > len(text)
            except vault_mod.VaultError:
                # A sealed text row without a loaded key must not kill the
                # whole Quick Look: meta, thumbnail and actions stay usable.
                text = ""
                text_truncated = False
            # Older indexes have no extracted body for files that used to be
            # "other". Parse on demand so Quick Look shows what is inside even
            # before the next full index run.
            if not text and row["kind"] != "image":
                from .extract import extract_text
                path = Path(row["path"])
                if path.is_file():
                    try:
                        text = extract_text(path, row["kind"], max_bytes=max(limit * 4, 8192))[:limit]
                    except Exception:
                        text = ""
        finally:
            store.close()

        self._json(
            {
                "file_id": file_id,
                "path": row["path"],
                "name": row["path"].rsplit("\\", 1)[-1].rsplit("/", 1)[-1],
                "kind": row["kind"],
                "size": row["size"],
                "mtime": row["mtime"],
                "opens": int(usage["opens"]) if usage else 0,
                "exists": Path(row["path"]).exists(),
                "text": text,
                "truncated": text_truncated,
                "image": None
                if image is None
                else {
                    "width": image["width"],
                    "height": image["height"],
                    "thumb": _thumb_url(file_id),
                    "ocr": (
                        make_snippet(
                            _json_text(image["ocr_text"]), requested_query, window=limit
                        )
                        if requested_query
                        else _json_text(image["ocr_text"])[:limit]
                    ),
                },
            }
        )

    def _open_file(self, query: dict, reveal: bool) -> None:
        file_id = _int_param(query, "id", 0, 0)
        if not file_id:
            self._error("id required")
            return
        store = self._store()
        try:
            row = store.file_by_id(file_id)
        finally:
            store.close()
        if row is None:
            self._error("unknown file", 404)
            return
        path = row["path"]
        if not Path(path).exists():
            self._error("file is gone from disk", 410)
            return
        # "Reveal in folder" uses explorer and is safe; "Open" uses the OS
        # shell association, which would execute a .bat/.exe from a search
        # result. An index entry is not proof that the user meant to run it.
        if not reveal and Path(path).suffix.lower() in {
            ".bat", ".cmd", ".exe", ".msi", ".scr", ".ps1", ".vbs",
            ".js", ".jar", ".lnk", ".url", ".reg", ".hta",
        }:
            self._error("refusing to launch an executable file; use 'show in folder'")
            return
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

    def _do_post(self) -> None:
        if not self._host_ok():
            self._error("bad host", 403)
            return
        parsed = urlparse(self.path)
        if not self._api_gate(parsed.path):
            # The body is still unread; close so keep-alive does not parse the
            # next request out of these bytes.
            self.close_connection = True
            return
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json" and not self.headers.get("Origin"):
            # Ambient POSTs (scripts/curl) must declare JSON. A browser always
            # sends Origin on POST and `_host_ok` already pinned it to this
            # exact host:port, so same-origin UI calls that post `{}` without a
            # Content-Type keep working while a cross-site form cannot reach
            # any write route.
            self.close_connection = True
            self._error("Content-Type must be application/json", 415)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            # The body is still unread; a keep-alive peer would otherwise have
            # its next request parsed from the leftover bytes.
            self.close_connection = True
            self._error("invalid content length")
            return
        if length < 0 or length > MAX_POST_BYTES:
            self.close_connection = True
            self._error("payload too large", 413)
            return
        raw = self.rfile.read(length) if length else b"{}"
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
        if argument == "payload":
            handler(payload)
        else:
            handler()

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
        memory = ScreenMemory(self.config.home)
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
        roots = dedupe_roots(payload.get("roots") or [])
        if not roots:
            self._error("roots required")
            return
        # Per-root rules are real, not decorative: a disabled root is not
        # walked and its extra excluded_dirs travel with this job only.
        rules = rules_for_roots(self.config.home, roots)
        roots = list(rules)
        if not roots:
            self._error("all requested roots are disabled by indexing rules", 409)
            return
        extra_dirs: set[str] = set()
        for rule in rules.values():
            extra_dirs.update(rule["excluded_dirs"])
        config = self.config
        if extra_dirs:
            config = replace(
                config, excluded_dirs=config.excluded_dirs | frozenset(extra_dirs)
            )
        prune = bool(payload.get("prune"))
        started = STATE.job.start(roots, config, self.db_path, prune)
        self._json({"started": started, "roots": roots}, 202 if started else 409)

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

        messages = payload if isinstance(payload, list) else [payload]
        responses = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            try:
                # McpServer keeps one Store for its lifetime; check_same_thread
                # is off, but that removes the error, not the race. Serialize
                # tool calls so two HTTP requests cannot use it at once.
                with MCP_LOCK:
                    if STATE.mcp is None:
                        from .mcp import McpServer

                        STATE.mcp = McpServer(self.db_path, self.config)
                    response = STATE.mcp.handle(message)
            except Exception as exc:  # a bad call must not drop the session
                response = {
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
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
        body = json.dumps(responses if isinstance(payload, list) else responses[0],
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
        if not payload.get("enabled", True):
            with STATE.watch_lock:
                if STATE.watcher is not None:
                    STATE.watcher.stop()
                    STATE.watcher = None
            self._json({"running": False, "roots": []})
            return

        roots = [str(root) for root in (payload.get("roots") or []) if str(root).strip()]
        if not roots:
            roots = _default_roots()
        if not roots:
            self._error("no folders to watch")
            return
        wanted = dedupe_roots(roots)
        # Idle-only: defer watcher cycles while the user is actively typing;
        # the UI sends {"enabled": true, "roots": [...], "idle_only": true}.
        idle_only = bool(payload.get("idle_only"))
        allow_remote = bool(payload.get("allow_remote"))

        with STATE.watch_lock:
            if STATE.watcher is not None and STATE.watcher.state.running and STATE.watcher.roots == wanted \
                    and STATE.watcher.idle_only == idle_only \
                    and STATE.watcher.allow_remote == allow_remote:
                self._json(STATE.watcher.state.as_dict())
                return
            if STATE.watcher is not None:
                STATE.watcher.stop()
            from .watch import Watcher

            STATE.watcher = Watcher(
                wanted, self.config, self.db_path,
                pause_when=lambda: STATE.job.running,
                idle_only=idle_only,
                allow_remote=allow_remote,
            )
            STATE.watcher.log = STATE.log.write  # type: ignore[assignment]
            STATE.watcher.start()
            snapshot = STATE.watcher.state.as_dict()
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
        raw = payload.get("ids") or []
        try:
            ids = sorted({int(item) for item in raw})
        except (TypeError, ValueError):
            self._error("ids must be integers")
            return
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
                    if path.exists():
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
        embedder = get_embedder("auto", self.config.model_dir)
        store = Store(self.db_path, embedder.name, embedder.dim, vector_backend=self.config.vector_backend)
        try:
            result = purge_indexed(store, categories=self.config.privacy_categories)
        finally:
            store.close()
        clear_search_cache()
        self._json(result)

    def _reindex(self) -> None:
        store = self._store()
        try:
            rows = store.conn.execute("SELECT DISTINCT path FROM files").fetchall()
        finally:
            store.close()
        # Parent folders of every indexed file; dedupe_roots also folds a
        # folder into its parent, so a rebuilt run walks each subtree once.
        roots = dedupe_roots({str(Path(row["path"]).parent) for row in rows})
        roots = sorted(roots, key=str.casefold)
        if not roots:
            self._error("index is empty", 409)
            return
        started = STATE.job.start(roots, self.config, self.db_path, False)
        self._json({"started": started, "roots": roots}, 202 if started else 409)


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
    candidates = [found[key] for key in ("Documents", "Downloads", "Desktop")]
    candidates += [pictures / "Screenshots", pictures / "Скриншоты", pictures]
    # Screenshots already sits inside Pictures: listing both made the panel's
    # folder list show the same tree twice and walk every screenshot twice.
    return dedupe_roots(str(path) for path in candidates if path.is_dir())


def start_server(
    db_path: Path,
    config: IndexConfig,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
) -> tuple[ThreadingHTTPServer, str]:
    """Bind the UI server without serving yet, and return it with its URL.

    Split out from `serve()` so the desktop window can run the same server on a
    background thread and shut it down when the window closes. Two processes
    would mean two ports, two caches and two copies of the index open — the
    window must own the server, not sit next to it.
    """
    Handler.config = config
    Handler.db_path = db_path
    STATE.ready.update(
        {
            "ready": False,
            "stage": "boot",
            "warm_ms": None,
            "at": None,
            "error": None,
            "started": time.time(),
        }
    )

    server = None
    for candidate in range(port, port + 20):
        try:
            server = ThreadingHTTPServer((host, candidate), Handler)
            break
        except OSError:
            continue
    if server is None:
        raise RuntimeError("no free port in range")
    # The OS picks the port when `port=0`, and a busy 8765 silently moves the
    # bind. Either way the URL must describe the socket we actually own.
    bound_port = server.server_address[1]

    STATE.mcp = None
    STATE.mcp_token = mcp_token(config)
    # A fresh CSRF token per boot: a stale page from a previous run (or one
    # left open across a restart) must not keep working.
    STATE.session_token = _new_session_token()
    return server, f"http://{host}:{bound_port}/"


def prewarm(db_path: Path, config: IndexConfig) -> None:
    """Touch the index in the background so the first search is not the slow one."""
    threading.Thread(
        target=_prewarm, args=(db_path, config), name="autofind-prewarm", daemon=True
    ).start()


def _startup_self_test(db_path: Path) -> None:
    """A bounded integrity scan, off the boot path (thread) and quiet when fine.

    Problems are printed once: a corrupted index should be noticed the day it
    happens, not when a user searches for something and gets nothing.
    """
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


# Evergreen warm-up terms only: no dates, no machine-specific paths, and a
# bounded number of HTTP requests on every boot.
PREWARM_COMMON_QUERIES = ("invoice", "config", "README", "auth", "report", "search", "test", "договор")
PREWARM_RECENT_QUERIES = 5


def _prewarm_query_cache(port: int) -> None:
    """Re-run a few likely searches behind the boot screen.

    The result cache is keyed by query and safe to fill from a local request;
    warming it here makes the first keystroke of a session as fast as a repeat.
    """
    import urllib.parse
    import urllib.request

    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/api/stats", timeout=15) as response:
            stats = json.loads(response.read())
        recent = [item.get("q") or "" for item in stats.get("recent_searches", [])[:PREWARM_RECENT_QUERIES]]
        for query in dict.fromkeys(list(PREWARM_COMMON_QUERIES) + recent):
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
            params = {"q": "report", "limit": "12", "folder": folder, "warmup": "1"}
            try:
                url = f"{base}/api/search?" + urllib.parse.urlencode(params)
                with urllib.request.urlopen(url, timeout=20) as response:
                    response.read()
            except Exception:
                pass
    except Exception:
        pass


def _reclassify_kinds_quietly(db_path: Path) -> None:
    """Apply new extension rules to files indexed last week.

    Runs behind the boot screen: on 52k files it took ~13 s, and the window
    cannot open until the socket is bound, so doing it first made every start
    feel like a hang. A locked or read-only database must not stop the server.
    """
    try:
        from .store import reclassify_kinds

        changed = reclassify_kinds(db_path)
        if changed:
            STATE.log.write(f"reclassified {changed} file(s) with current extractors")
    except Exception:
        pass


def serve(
    db_path: Path,
    config: IndexConfig,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    open_browser: bool = False,
    url_path: str = "/",
) -> None:
    try:
        vault_mod.try_autoload(config.home)
    except vault_mod.VaultError:
        pass  # not sealed, or the key is gone - search surfaces it on demand
    server, url = start_server(db_path, config, host=host, port=port)
    bound_port = server.server_address[1]
    # flush: when stdout is a log file or a pipe, block buffering would hide
    # the address until the process exits — which is exactly when nobody needs
    # to know it any more.
    print(f"AutoFind UI  ->  {url}", flush=True)
    print(f"index       ->  {db_path}", flush=True)
    print(
        f"mcp (http)  ->  {url}mcp  "
        f"(bearer token in {config.home / 'mcp_token'})",
        flush=True,
    )
    prewarm(db_path, config)
    threading.Thread(
        target=_reclassify_kinds_quietly, args=(db_path,),
        name="autofind-reclassify", daemon=True,
    ).start()
    threading.Thread(
        target=_prewarm_query_cache, args=(bound_port,),
        name="autofind-query-cache", daemon=True,
    ).start()
    STATE.log.write(f"server started at {url}, index {db_path}")
    threading.Thread(
        target=_startup_self_test, args=(db_path,), name="autofind-selftest", daemon=True
    ).start()
    # Search writes (recent searches, usage, pins) keep the WAL growing in a
    # long-lived server; without a checkpoint a week of typing can leave a
    # WAL as large as the index itself. PASSIVE never blocks readers.
    def _checkpoint_loop() -> None:
        while True:
            time.sleep(WAL_CHECKPOINT_INTERVAL_S)
            try:
                with STATE.write_store_lock:
                    if STATE.write_store is not None:
                        STATE.write_store.conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except Exception:
                pass

    threading.Thread(
        target=_checkpoint_loop, name="autofind-wal-checkpoint", daemon=True
    ).start()
    if open_browser:
        target = url.rstrip("/") + "/" + str(url_path).lstrip("/")
        threading.Timer(0.6, lambda: _open_browser(target)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping")
    finally:
        STATE.log.write("server stopped")
        STATE.read_stores.close_all()
        server.server_close()
        if STATE.mcp is not None:
            STATE.mcp.close()
        # `_prewarm` keeps this reader open for the life of the server so the
        # pack matrix stays mapped; without closing it the index file stays
        # locked on Windows after shutdown.
        if STATE.reader is not None:
            try:
                STATE.reader.close()
            except Exception:
                pass
            STATE.reader = None
        close_write_store()


def _prewarm(db_path: Path, config: IndexConfig) -> None:
    """Touch the vector store before the first user query.

    With the pack backend this is an mmap plus one warm-up scan, not a 2.6 s
    matrix build: the point is to fault the pages in on a background thread
    instead of on the first keystroke. The Store then stays open for the life
    of the server: every UI request opens a short-lived Store, and without one
    live reader the pack cache would unmap the matrix between requests and the
    next query would fault the pages in again.
    """
    started = time.perf_counter()
    STATE.ready["stage"] = "vectors"
    try:
        embedder = get_embedder("auto", config.model_dir)
        store = Store(db_path, embedder.name, embedder.dim, readonly=True,
                      cache=STATE.cache, vector_backend=config.vector_backend)
        if store.vector_backend == "pack":
            pack = store.pack()
            if pack is not None:
                pack.search(np.zeros(store.dim, dtype=np.float32), 1)
        else:
            store.packed_index()
        # The first query otherwise pays for the name index and the sealed
        # BM25 header. Build both behind the boot screen, but do not materialise
        # every lowered name: that view cost ~50-80 MiB at 1M files. A one-hit
        # literal probe warms the blob and offsets without the Python strings.
        try:
            from .nameindex import load as load_nameindex
            load_nameindex(store).search("a", 1)
        except Exception:
            pass
        try:
            # wait=0: start the build, do not join it. Under seal this is a
            # full re-tokenization (~85 s at 763k chunks) and joining it kept
            # the boot screen up for the whole time.
            store.inram_bm25(wait=0)
        except Exception:
            pass
        # Warm pages faulted in; the checkout goes back so a future rebuild can
        # replace the file. The pack itself stays cached and warm — the checkout
        # only protected it from being closed mid-search.
        store.release_pack()
        STATE.reader = store  # held, never closed: the resident reader
    except Exception as exc:
        STATE.ready["error"] = str(exc)[:MAX_TEXT_FIELD_CHARS]
    finally:
        STATE.ready["stage"] = "ready"
        STATE.ready["warm_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
        STATE.ready["at"] = time.time()
        STATE.ready["ready"] = True

    # After STATE.ready, not before: the window opens on time and this runs behind it.
    # An index built before the `symbols` table existed would otherwise answer
    # `sym:` with nothing until the next re-index, which looks like a broken
    # feature rather than a migration that has not run yet.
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
