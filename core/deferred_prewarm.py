"""Conservative rank warm-up deferral for an actually hidden native window."""
from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# A tiny name index has the same vectorized path on an ordinary cold query.
# Larger corpora must already have a reopenable sidecar to shift warm-up.
TINY_NAMES = 4096
DEMAND_WAIT_S = 2.0


def _hidden_native_window(pid: int) -> bool:
    """Inspect only the known launching shell's own main HWND, not the desktop."""
    import ctypes
    from ctypes import wintypes

    import psutil

    if psutil.Process(pid).name().lower() != "autofind-shell.exe":
        return False
    user = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    found: list[bool] = []

    @callback_type
    def visit(hwnd, _):
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            title = ctypes.create_unicode_buffer(256)
            user.GetWindowTextW(hwnd, title, len(title))
            if title.value == "AutoFind":
                found.append(bool(user.IsWindowVisible(hwnd)))
        return True

    if not user.EnumWindows(visit, 0):
        return False
    return found == [False]  # exactly one identified main window, actually hidden


def requested(home: Path, open_browser: bool) -> bool:
    """Only real native hidden startup, not arbitrary CLI serve/browser runs."""
    if (sys.platform != "win32" or open_browser
            or os.environ.get("AUTOFIND_DEFER_HIDDEN_PREWARM", "0") != "1"
            or os.environ.get("AUTOFIND_LAZY_WEBVIEW", "0").lower() not in ("1", "true", "yes", "on")):
        return False
    try:
        # The existing shell publishes its PID before spawning the backend.
        # It also applies persisted start-minimized settings, which is why
        # AUTOFIND_HIDDEN alone cannot certify actual window visibility.
        pid = int((home / "shell.pid").read_text(encoding="ascii").strip())
        return pid > 0 and pid == os.getppid() and _hidden_native_window(pid)
    except Exception:
        return False


@dataclass(frozen=True)
class Snapshot:
    identity: tuple[int, int]
    names: tuple
    chunks: tuple
    name_count: int


def snapshot(store) -> Snapshot | None:
    """A committed, unsealed name/content identity; no speculative rank load."""
    from . import nameindex, store_generation

    if store.sealed or not nameindex._can_persist_sidecar(store):
        return None
    if store.conn.in_transaction:
        return None
    names_clock = store.generation_token("names")
    content_clock = store.generation_token("content")
    if store_generation.enabled() and store_generation.tracking_present(store.conn):
        if names_clock is None or content_clock is None:
            return None
    names: tuple[Any, ...]
    if names_clock is None:
        legacy_names = nameindex._verified_name_fingerprint(store)
        if legacy_names is None:
            return None
        names = legacy_names
        count = int(names[0])
    else:
        names = store_generation.fingerprint_words(names_clock)
        count = int(store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
    content = store._chunks_fingerprint(content_clock) if content_clock is not None else store._chunks_fingerprint()
    identity = nameindex._file_identity(store.path)
    if identity is None:
        return None
    return Snapshot(identity, names, content, count)


def prove_reopenable(store) -> Snapshot | None:
    """Reject missing/cold/corrupt rankers rather than shifting ranking behavior.

    Ordinary cold name searches can nominate via SQL at large corpus sizes,
    and first FTS results can differ from a warm BM25 ranker. Prove that the
    exact same existing sidecars can reopen, using their canonical readers.
    Discard these temporary views and do not publish or fault their full data.
    """
    from . import nameindex
    from .store import _BM25_LOCK, INRAM_BM25_MIN_CHUNKS

    try:
        before = snapshot(store)
        if before is None:
            return None
        with _BM25_LOCK:
            if before.name_count > TINY_NAMES:
                names = nameindex._load_sidecar(store, before.names)
                if names is None:
                    return None
                del names
            if before.chunks[1] >= INRAM_BM25_MIN_CHUNKS:
                ranker = store._load_bm25_memmap(before.chunks)
                if ranker is None:
                    return None
                del ranker
            return before if snapshot(store) == before else None
    except Exception:
        return None


class DeferredWarm:
    """One startup and at most one demand warm, per owning server instance."""
    def __init__(self) -> None:
        self.startup_done = threading.Event()
        self.lock = threading.Lock()
        self.accepted = False
        self.pending: Snapshot | None = None
        self.status = "checking"

    def finish_startup(self, proof: Snapshot | None) -> None:
        self.pending = proof
        self.accepted = proof is not None
        self.status = "deferred" if self.accepted else "legacy-prewarm"
        self.startup_done.set()

    def activate(self, state: Any, stopped: Callable[[], bool], prime: Callable) -> None:
        """All callers already hold an index admission lease.

        No new background job and no speculative wait for a cold rebuild.
        If the index changed or is being indexed, use the normal query path
        (which checks its own generations) instead of warming old snapshots.
        """
        if not self.startup_done.wait(DEMAND_WAIT_S):
            return  # same early-query behavior as the existing boot path
        if not self.accepted:
            return
        if not self.lock.acquire(timeout=DEMAND_WAIT_S):
            return  # canonical cache locks still arbitrate actual query demand
        try:
            proof, self.pending = self.pending, None
            if proof is None:
                return
            self.status = "on-demand"
            reader = state.reader
            if reader is None or stopped() or state.job.running:
                return
            try:
                if snapshot(reader) != proof:
                    return
                # Sidecars may also disappear without a corpus revision.
                # Revalidate before forcing any speculative work into a real
                # request; the ordinary query path is the fallback.
                if prove_reopenable(reader) != proof or stopped() or state.job.running:
                    return
                prime(reader)
                self.status = "primed-on-demand"
            except Exception:
                # A warm-up failure must not block or substitute the query.
                self.status = "on-demand"
        finally:
            self.lock.release()
