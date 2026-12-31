"""One server lifetime owns the process-wide profile and its work.

ThreadingHTTPServer daemon connection threads may outlive a listening socket.
Request admission and background ownership therefore govern profile safety,
not socket closure alone. A slow retirement keeps the profile lease until its
last borrower has returned; a second profile cannot take over in the gap.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import ThreadingHTTPServer

DRAIN_GRACE_SECONDS = 2.0


class ProfileRelease:
    """Transfer an already-held profile lock to the server on successful bind."""

    def __init__(self, release: Callable[[], None]) -> None:
        self._release = release
        self.transferred = False
        self._done = False
        self._lock = threading.Lock()

    def release(self) -> None:
        with self._lock:
            if self._done:
                return
            self._done = True
        self._release()

    def release_if_unclaimed(self) -> None:
        if not self.transferred:
            self.release()


class ServerLifetime:
    def __init__(self) -> None:
        self.stop = threading.Event()
        self._condition = threading.Condition()
        self._requests = 0
        self._workers: set[threading.Thread] = set()
        self._release_profile: ProfileRelease | None = None
        self._retire_lock = threading.Lock()
        self._retiring = False
        self.closed = threading.Event()

    def adopt(self, lease: ProfileRelease) -> None:
        with self._condition:
            if self.stop.is_set() or self._release_profile is not None:
                raise RuntimeError("profile lease cannot be transferred")
            self._release_profile = lease
            lease.transferred = True

    @contextmanager
    def request(self) -> Iterator[bool]:
        with self._condition:
            allowed = not self.stop.is_set()
            if allowed:
                self._requests += 1
        try:
            yield allowed
        finally:
            if allowed:
                with self._condition:
                    self._requests -= 1
                    self._condition.notify_all()

    def spawn(self, name: str, target: Callable, args: tuple = (), delay: float = 0.0) -> threading.Thread | None:
        def run() -> None:
            try:
                if not self.stop.wait(delay):
                    target(*args)
            finally:
                with self._condition:
                    self._workers.discard(threading.current_thread())
                    self._condition.notify_all()
        with self._condition:
            if self.stop.is_set():
                return None
            thread = threading.Thread(target=run, daemon=True, name=name)
            self._workers.add(thread)
            try:
                thread.start()
            except BaseException:
                self._workers.discard(thread)
                raise
            return thread

    def begin_close(self) -> None:
        with self._condition:
            self.stop.set()
            self._condition.notify_all()

    def retire(self, external_idle: Callable[[], bool], cleanup: Callable[[], None]) -> None:
        with self._retire_lock:
            if self._retiring:
                return
            self._retiring = True
        self.begin_close()

        def quiet() -> bool:
            with self._condition:
                own_work = self._requests or self._workers
            # Only stop/watch/join external work after admitted handlers have
            # returned; otherwise an already admitted request can launch it.
            return not own_work and external_idle()

        def drain(deadline: float | None = None) -> bool:
            while not quiet():
                if deadline is not None and time.monotonic() >= deadline:
                    return False
                with self._condition:
                    self._condition.wait(.05)
            return True

        def finish() -> None:
            # Cleanup must complete before profile handoff. If it raises, keep
            # admission closed and retain the lease rather than reopen unsafe.
            cleanup()
            if self._release_profile is not None:
                self._release_profile.release()
            self.closed.set()

        if drain(time.monotonic() + DRAIN_GRACE_SECONDS):
            finish()
        else:
            def later() -> None:
                drain()
                finish()
            # A non-daemon retirement worker keeps the profile lock on slow
            # indexing/OCR until real cleanup, even after the UI disappears.
            threading.Thread(target=later, name="autofind-retire", daemon=False).start()


class ManagedHTTPServer(ThreadingHTTPServer):
    """A listener with explicit service-lifetime shutdown, including no-start."""

    def __init__(self, address, handler, lifetime: ServerLifetime, retire: Callable[[], None]) -> None:
        self.lifetime = lifetime
        self._retire = retire
        self._serve_lock = threading.Lock()
        self._serving_thread: threading.Thread | None = None
        self._initialized = False
        super().__init__(address, handler)
        self._initialized = True

    def serve_forever(self, poll_interval: float = 0.1) -> None:
        with self._serve_lock:
            if self.lifetime.stop.is_set():
                return
            if self._serving_thread is not None:
                raise RuntimeError("server is already serving")
            self._serving_thread = threading.current_thread()
        try:
            super().serve_forever(poll_interval=poll_interval)
        finally:
            with self._serve_lock:
                self._serving_thread = None

    def shutdown(self) -> None:
        self.lifetime.begin_close()
        with self._serve_lock:
            serving = self._serving_thread
        if serving is threading.current_thread():
            raise RuntimeError("server shutdown must be called from another thread")
        if serving is not None:
            super().shutdown()

    def server_close(self) -> None:
        if not self._initialized:
            super().server_close()
            return
        self.shutdown()
        super().server_close()
        self._retire()
