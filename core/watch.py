"""Live index updates.

Windows: the directories push, we do not ask. A thread per root blocks in
ReadDirectoryChangesW and every create/write/delete lands here within
milliseconds; a batch is applied once the file has been quiet for `settle`
seconds, so a document being written is indexed once at the end instead of five
times while it grows. A slow full-tree resync (every minute or so) remains as a
safety net, because event streams are lossy by nature — the kernel reports a
buffer overflow instead of the missed events, and network shares are famously
unreliable at this.

Everywhere else (and for roots the OS refuses to watch): polling, one stat per
file every few seconds — cheap, and it works where the event APIs do not.

Writes are serialised with the full-index job: if a manual index is running the
watcher skips the cycle rather than fighting for the SQLite write lock.
"""

from __future__ import annotations

import math
import os
import stat
import struct
import sys
import threading
import time
from array import array
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from . import vault as _vault_mod
from .config import IndexConfig, eligible_roots
from .embed import get_embedder, get_visual_embedder
from .idle import IDLE_THRESHOLD_S, IdleGate
from .index_scan import eligible_changed_paths, scan_entries
from .indexer import IndexCancelled, run_index
from .store import Store
from .store_metadata import iter_file_path_rows

Stamp = tuple[int, float]


def _path_kind(path: str) -> Literal["file", "other", "missing", "unknown"]:
    """Separate confirmed absence from transient filesystem failures."""
    try:
        mode = Path(path).stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError:
        return "unknown"
    return "file" if stat.S_ISREG(mode) else "other"


class _CompactSnapshot(Mapping[str, Stamp]):
    """Ordered path map with fixed-width stat values instead of per-file tuples."""

    __slots__ = ("_exceptional", "_mtimes", "_paths", "_positions", "_sizes")

    def __init__(self) -> None:
        self._positions: dict[str, int] = {}
        self._paths: list[str] = []
        self._sizes = array("q")
        self._mtimes = array("d")
        self._exceptional: dict[int, Stamp] = {}

    def __len__(self) -> int:
        return len(self._paths)

    def __iter__(self) -> Iterator[str]:
        return iter(self._paths)

    def __contains__(self, path: object) -> bool:
        return path in self._positions

    def __getitem__(self, path: str) -> Stamp:
        index = self._positions[path]
        if index in self._exceptional:
            return self._exceptional[index]
        return self._sizes[index], self._mtimes[index]

    def __setitem__(self, path: str, stamp: Stamp) -> None:
        index = self._positions.get(path)
        if index is None:
            index = len(self._paths)
            self._positions[path] = index
            self._paths.append(path)
            self._sizes.append(0)
            self._mtimes.append(0.0)
        size, mtime = stamp
        if (type(size) is int and -(1 << 63) <= size < (1 << 63)
                and type(mtime) is float and not math.isnan(mtime)):
            self._sizes[index] = size
            self._mtimes[index] = mtime
            self._exceptional.pop(index, None)
        else:
            # Unusual/mock stamps retain exact Python equality/identity.
            self._exceptional[index] = stamp

    def canonical_path(self, path: str) -> str:
        index = self._positions.get(path)
        return self._paths[index] if index is not None else path


Snapshot = dict[str, Stamp] | _CompactSnapshot
MAX_PENDING_EVENTS = 16_384


@dataclass(slots=True)
class WatchState:
    running: bool = False
    mode: str = "poll"  # "events" (ReadDirectoryChangesW) or "poll"
    cycles: int = 0
    added: int = 0
    updated: int = 0
    removed: int = 0
    indexed_chunks: int = 0
    last_run: float = 0.0
    last_batch: int = 0
    last_error: str | None = None
    roots: list[str] = field(default_factory=list)
    idle_only: bool = False

    def as_dict(self) -> dict:
        return {
            "running": self.running,
            "mode": self.mode,
            "cycles": self.cycles,
            "added": self.added,
            "updated": self.updated,
            "removed": self.removed,
            "indexed_chunks": self.indexed_chunks,
            "last_run": self.last_run,
            "last_batch": self.last_batch,
            "last_error": self.last_error,
            "roots": list(self.roots),
            "idle_only": self.idle_only,
        }


class Watcher:
    def __init__(
        self,
        roots: Sequence[str | Path],
        config: IndexConfig,
        db_path: str | Path,
        interval: float | None = None,
        settle: float | None = None,
        on_batch: Callable[[list[str], list[str], dict], None] | None = None,
        pause_when: Callable[[], bool] | None = None,
        idle_only: bool = False,
        idle_min: float = IDLE_THRESHOLD_S,
        allow_remote: bool = False,
    ) -> None:
        # A root disabled in index-rules.json must not be watched either.
        self.roots = eligible_roots(config.home, [str(Path(root).expanduser()) for root in roots])
        self.config = config
        self.db_path = Path(db_path)
        self.interval = interval if interval is not None else config.watch_interval
        self.settle = settle if settle is not None else config.watch_settle
        self.on_batch = on_batch
        self.pause_when = pause_when
        # Idle-only mode: a whole watcher cycle waits until the user has been
        # away from keyboard for `idle_min` seconds. Detection failing keeps
        # indexing running — see core.idle.IdleGate.
        self.idle_only = bool(idle_only)
        self._idle_gate = IdleGate(min_idle=idle_min)
        self.allow_remote = bool(allow_remote)
        from . import drives as _drives

        self._drive_type = _drives.drive_type
        self.state = WatchState(roots=self.roots, idle_only=self.idle_only)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._skip_prefix = str(config.home.resolve()).lower()
        self._skip_path = str(self.db_path.resolve()).lower()
        self._scan_errors: list[tuple[str, str]] = []
        # Optional logging hook (message, level) — the server wires its
        # rotating log in, so watcher problems outlive the console window.
        self.log = None

    def _note_error(self, message: str) -> None:
        """Set the visible error and, when wired, put it in the event log."""
        self.state.last_error = message
        if self.log is not None:
            try:
                self.log(message, "error")
            except Exception:
                pass

    # ------------------------------------------------------------- lifecycle

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self.state.running = True
        self._thread = threading.Thread(target=self.run, name="autofind-watch", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> bool:
        """Request stop; True only once the writer has actually returned."""
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout)
        stopped = not (self._thread and self._thread.is_alive())
        if stopped:
            self.state.running = False
        return stopped

    def run(self) -> None:
        # The same guard as `autofind index`: a network root is a conscious
        # decision, because watching a share reports deletions when the
        # connection blips and the resync then trusts a partial snapshot.
        # `self._drive_type` is injectable so tests need no real share.
        from .drives import remote_roots

        remote = remote_roots(self.roots, type_fn=self._drive_type)
        if remote and not self.allow_remote:
            self._note_error(
                "roots on network drives refused: " + ", ".join(remote)
                + " (pass allow_remote to index them anyway)"
            )
            # `start()` already set running=True and spawned this thread. The
            # early return skips the common finally below, so clear the flag
            # here or watch_forever() spins forever with no watcher behind it.
            self.state.running = False
            return
        store = None
        fan = None
        try:
            embedder = get_embedder("auto", self.config.model_dir)
            visual = get_visual_embedder(self.config.model_dir)
            try:
                _vault_mod.load(self.config.home)
            except _vault_mod.VaultError:
                pass  # not sealed, or the key is gone - search surfaces it on demand
            store = Store(self.db_path, embedder.name, embedder.dim)
            # Arm the stream first: changes landing while the snapshot walks
            # the tree land in the fan and get applied (idempotently) after.
            fan = make_event_fan(self.roots, self._stop)
            self.state.mode = "events" if fan is not None else "poll"
            previous = self._snapshot()
            self.state.removed += self._drop_missing(store, previous)
            self.state.last_run = time.time()
            if fan is not None:
                self._run_events(store, embedder, visual, fan, previous)
            else:
                self._run_polling(store, embedder, visual, previous)
        except IndexCancelled as exc:
            if not self._stop.is_set():
                self._note_error(f"{type(exc).__name__}: {exc}")
        except Exception as exc:
            self._note_error(f"{type(exc).__name__}: {exc}")
        finally:
            if fan is not None:
                fan.stop()
            if store is not None:
                store.close()
            self.state.running = False

    def _deferred(self) -> bool:
        """A cycle should be skipped: a job runs, or the user is active."""
        if self.pause_when and self.pause_when():
            return True
        return self.idle_only and not self._idle_gate.ready()

    def _run_polling(self, store, embedder, visual, previous: Snapshot) -> None:
        while not self._stop.wait(self.interval):
            if self._deferred():
                continue
            try:
                current = self._snapshot(previous)
                changed, removed = self._diff(previous, current)
                if changed or removed:
                    self._apply(store, embedder, visual, changed, removed)
                previous = current
                self.state.cycles += 1
            except IndexCancelled:
                raise  # normal stop is handled by the owner of the Watcher
            except Exception as exc:  # a broken batch must not kill the watcher
                self._note_error(f"{type(exc).__name__}: {exc}")

    def _run_events(self, store, embedder, visual, fan: EventFan, previous: Snapshot) -> None:
        # The fan was armed before the initial snapshot. Reuse that snapshot
        # so a change between startup and this loop remains visible to resync,
        # and large roots do not have to be scanned twice at startup.
        pending: dict[str, float] = {}  # path -> when the last event for it landed
        resync = max(self.interval * 15, 60.0)
        last_resync = time.time()
        last_cycle = last_resync
        overflow_due: float | None = None
        while not self._stop.wait(0.2):
            if self._deferred():
                continue
            try:
                now = time.time()
                for path in fan.drain():
                    if self._owns(path):
                        pending[path] = now
                overflow = fan.take_overflow()
                if len(pending) > MAX_PENDING_EVENTS:
                    # A lost event is recoverable from a snapshot. Do not retain
                    # an ever-growing path dictionary during continuous writes.
                    pending.clear()
                    overflow = True
                if overflow and overflow_due is None:
                    # Allow an ordinary settling interval before repairing all
                    # missed notifications, rather than waiting a full minute.
                    overflow_due = now + max(self.settle, 0.2)
                ready = [path for path, seen in pending.items() if now - seen >= self.settle]
                for path in ready:
                    del pending[path]
                if ready:
                    self._apply_events(store, embedder, visual, ready)
                # Events are lossy: an overflow is reported instead of the
                # missed names, and some editors write in ways the filters
                # miss. A slow full diff catches whatever the stream dropped.
                if now - last_resync >= resync or (overflow_due is not None and now >= overflow_due):
                    # Do not retry a failing full-tree scan every 200ms. A
                    # pending overflow still gets a short retry after backoff.
                    last_resync = now
                    if overflow_due is not None:
                        overflow_due = now + max(self.settle, 2.0)
                    current = self._snapshot(previous)
                    changed, removed = self._diff(previous, current)
                    if changed or removed:
                        self._apply(store, embedder, visual, changed, removed)
                    previous = current
                    overflow_due = None
                # The event loop ticks every 0.2 s, but a "cycle" is one
                # polling-sized pass. Counting every tick inflated the counter
                # by ~1/interval (10x at the 2 s default). Deferred iterations
                # are skipped above, so active-user tests still see zero.
                if now - last_cycle >= self.interval:
                    last_cycle = now
                    self.state.cycles += 1
            except IndexCancelled:
                raise  # normal stop is handled by the owner of the Watcher
            except Exception as exc:  # a broken batch must not kill the watcher
                self._note_error(f"{type(exc).__name__}: {exc}")
            if fan.broken:
                self.state.mode = "poll"
                self._run_polling(store, embedder, visual, previous)
                return

    def _apply_events(self, store: Store, embedder, visual, paths: list[str]) -> None:
        changed: list[str] = []
        removed: list[str] = []
        for path in paths:
            kind = _path_kind(path)
            if kind == "file":
                changed.append(path)
            elif kind != "unknown":
                removed.append(path)
            # A locked/unavailable file can be retried on the next event or
            # snapshot. Dropping its id here would also drop pins and notes.
        # run_index re-filters through the scanner: kinds, size limits, privacy
        # and .gitignore parity are decided there, not here.
        if changed or removed:
            self._apply(store, embedder, visual, changed, removed)

    # ---------------------------------------------------------------- diffing

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise IndexCancelled("watcher stopped")

    def _snapshot(self, previous: Snapshot | None = None) -> Snapshot:
        self._check_stop()
        now = time.time()
        compact = os.environ.get("AUTOFIND_COMPACT_WATCH_SNAPSHOT", "0") == "1"
        state: Snapshot = _CompactSnapshot() if compact else {}
        errors: list[tuple[str, str]] = []
        _roots, entries = scan_entries(
            self.roots, self.config, [], errors, checkpoint=self._check_stop,
        )
        for entry in entries:
            if not self._owns(entry.path):
                continue
            path = (previous.canonical_path(entry.path)
                    if compact and isinstance(previous, _CompactSnapshot) else entry.path)
            if now - entry.mtime < self.settle:
                # A file still being written is not a deletion. Keep its old
                # stamp until settled, so the next stable snapshot detects it.
                if previous is not None and path in previous:
                    state[path] = previous[path]
                continue
            state[path] = (entry.size, entry.mtime)
        if previous is not None:
            failed_roots = [root for root, _ in errors]
            for i, (path, stamp) in enumerate(previous.items()):
                if i % 64 == 0:
                    self._check_stop()
                if path in state:
                    continue
                if Store._within_roots(path, failed_roots):
                    state[path] = stamp
                    continue
                # The scanner may omit a temporarily truncated file before it
                # has a chance to report its mtime. Preserve the old stamp
                # during settling just as with an eligible file.
                try:
                    if now - Path(path).stat().st_mtime < self.settle:
                        state[path] = stamp
                except (FileNotFoundError, NotADirectoryError):
                    pass
                except OSError:
                    state[path] = stamp  # unknown; retry without emitting a deletion
        # A partial scan is never a snapshot: no diff or startup prune follows
        # a stop, and the next start uses its ordinary complete scan.
        self._check_stop()
        self._scan_errors = errors
        return state

    def _owns(self, path: str) -> bool:
        lowered = path.lower()
        if lowered == self._skip_path or lowered == self._skip_prefix or lowered.startswith(self._skip_prefix.rstrip("\\/") + os.sep):
            return False
        return True

    def _diff(self, previous: Snapshot, current: Snapshot) -> tuple[list[str], list[str]]:
        changed = [path for path, stamp in current.items() if previous.get(path) != stamp]
        removed = [path for path in previous if path not in current]
        return changed, removed

    def _drop_missing(self, store: Store, known: Snapshot) -> int:
        """Forget files the index still lists under our roots but disk no longer has.

        Without this pass a watcher started after a deletion would keep serving
        a file that is gone: it only knows about changes it saw itself.
        """
        removed = 0
        roots = {root.lower().rstrip("\\/") for root in self.roots}
        if not roots:
            return 0
        prefixes = tuple(root + sep for root in roots for sep in ("\\", "/"))
        failed_roots = [root for root, _ in self._scan_errors]
        # Avoid materializing the entire index even when only a small root
        # is watched; the shared Store helper uses bounded deletion-safe pages.
        for row in iter_file_path_rows(store.conn):
            path = row["path"]
            lowered = path.lower()
            if lowered not in roots and not lowered.startswith(prefixes):
                continue
            if path in known or Store._within_roots(path, failed_roots) or _path_kind(path) != "missing":
                continue
            store.drop_file(int(row["id"]))
            removed += 1
        if removed:
            store.commit()
            if self.on_batch:
                self.on_batch([], [], {"removed": removed, "indexed": 0, "chunks": 0, "failed": 0})
        return removed

    # ---------------------------------------------------------------- applying

    def _apply(self, store: Store, embedder, visual, changed: list[str], removed: list[str]) -> None:
        report: dict = {"indexed": 0, "chunks": 0, "removed": 0, "failed": 0}
        changed = eligible_changed_paths(changed, self.roots, self.config)
        if changed:
            stats = run_index(changed, self.config, store, embedder, visual)
            report["indexed"] = stats.indexed
            report["chunks"] = stats.chunks
            report["failed"] = stats.failed
            self.state.indexed_chunks += stats.chunks
        for path in removed:
            # Network shares and removable volumes can disappear temporarily.
            # A missing watched root isn't evidence its indexed files were deleted.
            if not any(Path(root).exists() and Store._within_roots(path, [root]) for root in self.roots):
                continue
            row = store.get_file(path)
            if row is not None:
                store.drop_file(int(row["id"]))
                report["removed"] += 1
        store.commit()

        self.state.added += report["indexed"]
        self.state.removed += report["removed"]
        self.state.last_batch = len(changed) + len(removed)
        self.state.last_run = time.time()
        if self.on_batch:
            self.on_batch(changed, removed, report)


# ------------------------------------------------------------- event fan (Win32)

# Windows pushes directory changes; reading the stream costs one blocked call
# per burst instead of one walk per interval. The ctypes plumbing is small and
# honest, and keeps the watcher dependency-free — the polling path below stays
# for every platform (and every root) where this stream is not available.

RDCW_FILTER = (  # FILE_NOTIFY_CHANGE_*
    0x1  # FILE_NAME: create/delete/rename
    | 0x2  # DIR_NAME: new folders arrive with their contents
    | 0x8  # SIZE
    | 0x10  # LAST_WRITE
    | 0x40  # CREATION
)

BUFFER_BYTES = 64 * 1024
ACTIONS = {1: "added", 2: "removed", 3: "modified", 4: "renamed-old", 5: "renamed-new"}


class EventFan:
    """Changed paths from every watched root, drained from one place.

    `broken` flips on when a root handle dies (a watched folder deleted, a
    network drive gone); the watcher then falls back to polling rather than
    pretending to see changes.
    """

    def __init__(self, roots: Sequence[str], stop: threading.Event) -> None:
        self._lock = threading.Lock()
        self._events: set[str] = set()
        self._overflow = threading.Event()
        self._stop = stop
        self.broken = False
        self._threads: list[threading.Thread] = []
        # Blocking ReadDirectoryChangesW calls need their handles cancelled on
        # stop; setting an Event alone cannot wake them.
        self._handles: list[int] = []
        for root in roots:
            thread = threading.Thread(
                target=self._watch_root, args=(root, stop), name="autofind-fswatch", daemon=True
            )
            self._threads.append(thread)
            thread.start()

    def drain(self) -> list[str]:
        with self._lock:
            paths = list(self._events)
            self._events.clear()
        return paths

    def take_overflow(self) -> bool:
        """Atomically acknowledge a lossy notification burst."""
        with self._lock:
            overflow = self._overflow.is_set()
            self._overflow.clear()
            return overflow

    def stop(self, timeout: float = 1.0) -> None:
        """Wake blocked readers and join them instead of leaking one thread per root."""
        self._stop.set()
        with self._lock:
            handles = list(self._handles)
        if handles:
            try:
                import ctypes
                from ctypes import wintypes

                cancel = ctypes.windll.kernel32.CancelIoEx
                cancel.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
                cancel.restype = wintypes.BOOL
                for handle in handles:
                    cancel(wintypes.HANDLE(handle), None)
            except Exception:
                pass  # best effort; a daemon thread still exits on the next event
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            remaining = max(0.0, deadline - time.monotonic())
            if remaining:
                thread.join(remaining)

    def _push(self, root: str, name: str) -> None:
        with self._lock:
            # A root such as `C:/docs` must not produce `C:/docs\file.txt`:
            # that path never matches the indexed one. Let Path own the join.
            path = str(Path(root) / name)
            if path not in self._events and len(self._events) >= MAX_PENDING_EVENTS:
                # The resync after overflow repairs notifications that cannot
                # fit in the bounded buffer; keep accepting subsequent paths.
                self._events.clear()
                self._overflow.set()
            self._events.add(path)

    def _watch_root(self, root: str, stop: threading.Event) -> None:
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateFileW.restype = wintypes.HANDLE
            kernel32.CreateFileW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
            ]
            kernel32.ReadDirectoryChangesW.restype = wintypes.BOOL
            kernel32.ReadDirectoryChangesW.argtypes = [
                wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, wintypes.BOOL,
                wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
                wintypes.LPVOID,
            ]
            invalid = wintypes.HANDLE(-1).value
            handle = kernel32.CreateFileW(
                root,
                0x1,  # FILE_LIST_DIRECTORY
                0x7,  # FILE_SHARE_READ | WRITE | DELETE
                None,
                3,  # OPEN_EXISTING
                0x02000000,  # FILE_FLAG_BACKUP_SEMANTICS: needed for directories
                None,
            )
            if handle in (None, invalid):
                self.broken = True  # root is a share or gone: poll instead
                return
            with self._lock:
                self._handles.append(handle)
            try:
                buffer = ctypes.create_string_buffer(BUFFER_BYTES)
                returned = wintypes.DWORD()
                while not stop.is_set():
                    # The synchronous call blocks until events arrive or the
                    # root disappears; stop is enforced by process exit (the
                    # thread is daemon) and by the broken-root path below.
                    ok = kernel32.ReadDirectoryChangesW(
                        handle, buffer, BUFFER_BYTES, True, RDCW_FILTER,
                        ctypes.byref(returned), None, None,
                    )
                    if not ok or returned.value == 0:
                        error = ctypes.get_last_error()
                        if stop.is_set() or error == 995:  # ERROR_OPERATION_ABORTED
                            return  # our own CancelIoEx, not a broken root
                        if error == 1022:  # ERROR_NOTIFY_ENUM_DIR: buffer overflow
                            with self._lock:
                                self._overflow.set()
                            continue
                        self.broken = True  # deleted root or dead handle
                        return
                    for _action, name in _parse_events(buffer.raw[: returned.value]):
                        self._push(root, name)
            finally:
                with self._lock:
                    if handle in self._handles:
                        self._handles.remove(handle)
                kernel32.CloseHandle(handle)
        except Exception:
            self.broken = True


def _parse_events(raw: bytes) -> list[tuple[int, str]]:
    """One FILE_NOTIFY_INFORMATION chain from the raw buffer."""
    events: list[tuple[int, str]] = []
    offset = 0
    while True:
        next_offset, action, name_bytes = struct.unpack_from("<III", raw, offset)
        name = raw[offset + 12 : offset + 12 + name_bytes].decode("utf-16-le").rstrip("\x00")
        if name:
            events.append((action, name))
        if next_offset == 0:
            break
        offset += next_offset
    return events


def make_event_fan(roots: Sequence[str], stop: threading.Event) -> EventFan | None:
    """The push-based fan on Windows, None where it cannot work."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes  # noqa: F401

        return EventFan(roots, stop)
    except Exception:
        return None


def watch_forever(watcher: Watcher) -> int:
    """Blocking run for the CLI: prints one line per batch until Ctrl+C.

    A `<db>.watch` file carries this process's pid while the run lasts, so
    `autofind watch-status` can tell a live watcher from a stale lock.
    """
    candidate_path = Path(str(watcher.db_path) + ".watch")
    try:
        candidate_path.write_text(str(os.getpid()), encoding="utf-8")
        lock_path: Path | None = candidate_path
    except OSError:
        lock_path = None  # a missing lock only costs watch-status its answer
    watcher.start()
    mode = "events (ReadDirectoryChangesW)" if watcher.state.mode == "events" else "polling"
    print(f"watching {len(watcher.roots)} root(s) via {mode}")
    for root in watcher.roots:
        print(f"  {root}")
    print("ctrl+c to stop")
    try:
        while watcher.state.running:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        watcher.stop()
        if lock_path is not None:
            try:
                lock_path.unlink()
            except OSError:
                pass
    state = watcher.state
    print(
        f"\nstopped after {state.cycles} cycles: "
        f"{state.added} indexed, {state.removed} removed, {state.indexed_chunks} chunks"
    )
    if state.last_error:
        print(f"last error: {state.last_error}")
    return 0
