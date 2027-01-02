"""One owner for the server's mutable singletons.

`core.api` used to keep twenty module-level globals — job, watcher, caches,
locks, tokens, readiness, MCP handle — and every new feature added another
`global` statement. They are all server-lifetime state, so they now live in a
single object constructed by `api.start_server`. Tests still reach it as
`api.STATE`, which makes it obvious what a test is resetting and prevents a
forgotten `global` from silently writing a second copy.

Constants (ports, CSP, route tables, limits) stay module constants: they are
not state and must not become mutable per-boot fields.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class AppState:
    """Mutable process-lifetime state. Fields are built by `api.start_server`."""

    job: Any = None
    job_lock: Any = None
    watch_lock: Any = None
    dup_lock: Any = None
    search_lock: Any = None
    mcp_lock: Any = None
    write_store_lock: Any = None
    watcher: Any = None
    cache: Any = None
    read_stores: Any = None
    soft_limit: Any = None
    log: Any = None
    ready: dict = field(default_factory=dict)
    health: dict = field(default_factory=dict)
    mcp: Any = None
    mcp_token: str = ""
    session_token: str = ""
    reader: Any = None
    deferred_warm: Any = None
    vault_tried: bool = False
    write_store: Any = None
    dup_cache: dict = field(default_factory=dict)
    search_cache: dict = field(default_factory=dict)
    search_cache_bytes: int = 0
    search_revision: int = 0
