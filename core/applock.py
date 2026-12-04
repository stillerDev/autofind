"""The single-instance lock, shared by the app and the CLI.

The window holds an exclusive byte lock on ``<home>/app.lock`` for its whole
life, so "is a server alive?" needs no network round trip: if the lock is
free, nothing is serving and a leftover ``app.port`` must be ignored. That
matters because a failed loopback connect is not free — on Windows a closed
port costs about two seconds of SYN retries before the CLI can fall back to
the local index, which is most of a cold search's wall time.
"""

from __future__ import annotations

import sys
from pathlib import Path

LOCK_FILE = "app.lock"


def try_acquire(home: Path):
    """Take the lock, or return None when another process already holds it."""
    home.mkdir(parents=True, exist_ok=True)
    handle = open(home / LOCK_FILE, "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def release(handle) -> None:
    """Drop the lock. A crash already dropped it; a missing handle is a no-op."""
    if handle is None:
        return
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            handle.close()
        except OSError:
            pass


def is_running(home: Path) -> bool:
    """True when a live app process holds the instance lock.

    A missing lock file is a definite "no" and must not be created as a side
    effect: `autofind search` should not touch the data directory just to ask.
    """
    if not (home / LOCK_FILE).exists():
        return False
    handle = try_acquire(home)
    if handle is None:
        return True
    release(handle)
    return False
