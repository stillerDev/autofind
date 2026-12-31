"""Read-only duplicate lookup and exact-pixel comparison for image workers."""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import suppress
from pathlib import Path
from typing import Literal, overload


class _WorkerTwinReader:
    """One read-only connection in a short-lived process-pool worker."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.thread_id = threading.get_ident()
        self.conn: sqlite3.Connection | None = None
        self.identity: tuple[int, int] | None = None

    def close(self) -> None:
        if self.conn is not None:
            with suppress(sqlite3.Error):
                self.conn.close()
        self.conn = None
        self.identity = None

    def _identity(self) -> tuple[int, int] | None:
        try:
            stamp = self.path.stat()
            return (int(stamp.st_dev), int(stamp.st_ino)) if stamp.st_ino else None
        except OSError:
            return None

    def get(self, path: Path) -> sqlite3.Connection | None:
        if threading.get_ident() != self.thread_id or Path(path) != self.path:
            return None
        identity = self._identity()
        if identity is None or identity != self.identity:
            self.close()
        if identity is None:
            return None
        if self.conn is None:
            try:
                self.conn = _open_reader(path)
                # A narrow lookup reads a handful of index pages. Do not retain
                # SQLite's default multi-megabyte cache in each image worker.
                self.conn.execute("PRAGMA cache_size=-128").close()
                if self._identity() != identity:
                    self.close()
                    return None
                self.identity = identity
            except (OSError, sqlite3.Error):
                self.close()
                return None
        return self.conn

    def current(self) -> bool:
        return self.identity is not None and self._identity() == self.identity


_WORKER_READER: _WorkerTwinReader | None = None


def configure_worker_twin_reader(path: Path) -> None:
    """Called exclusively by the process-pool initializer; never the GUI or thread pool."""
    global _WORKER_READER
    if _WORKER_READER is not None:
        _WORKER_READER.close()
        _WORKER_READER = None
    # The low-memory/diagnostic profile can keep one-shot readers.
    if os.environ.get("AUTOFIND_DISABLE_TWIN_REUSE") == "1":
        return
    from multiprocessing.util import Finalize

    _WORKER_READER = _WorkerTwinReader(path)
    Finalize(None, _WORKER_READER.close, exitpriority=10)


def _open_reader(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{Path(db_path).as_posix()}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=2, isolation_level=None)


@overload
def find_twin_image(db_path: Path, digest: str | bytes, phash: int, *,
                    exact_only: bool = False, include_exact: Literal[False] = False) -> str | None: ...


@overload
def find_twin_image(db_path: Path, digest: str | bytes, phash: int, *,
                    exact_only: bool = False, include_exact: Literal[True]) -> tuple[str, bool] | None: ...


def find_twin_image(db_path: Path, digest: str | bytes, phash: int, *,
                    exact_only: bool = False, include_exact: bool = False) -> str | tuple[str, bool] | None:
    """Find an image matching the digest first, then the perceptual hash.

    The worker never shares or writes through the parent Store. Process-pool
    workers may reuse one bounded read-only connection; all other callers use
    a short-lived connection. Every cursor closes before returning, so there
    is no retained read transaction or stale committed snapshot.
    """
    reader = _WORKER_READER
    try:
        conn = reader.get(db_path) if reader is not None else None
    except Exception:
        conn = None
    owned = conn is None
    try:
        if conn is None:
            conn = _open_reader(db_path)
    except Exception:
        return None
    cursor = None
    failed = False
    try:
        if exact_only:
            cursor = conn.execute("SELECT path FROM images WHERE sha256 = ? ORDER BY id LIMIT 1", (digest,))
        elif include_exact:
            # Both bounded index seeks choose the same earliest row as the
            # path-only query. Read digest evidence in this same snapshot.
            cursor = conn.execute(
                "SELECT path,sha256=? FROM images WHERE id=COALESCE("
                "(SELECT id FROM images WHERE sha256=? ORDER BY id LIMIT 1),"
                "(SELECT id FROM images WHERE phash=? ORDER BY id LIMIT 1))",
                (digest, digest, int(phash)),
            )
        else:
            cursor = conn.execute(
                # One snapshot: exact digest takes precedence, then the
                # earliest perceptual match. Both are bounded index seeks;
                # the OR + CASE sorter visited the entire collision group.
                "SELECT COALESCE("
                "(SELECT path FROM images WHERE sha256=? ORDER BY id LIMIT 1),"
                "(SELECT path FROM images WHERE phash=? ORDER BY id LIMIT 1))",
                (digest, int(phash)),
            )
        row = cursor.fetchone()
        if include_exact and not exact_only and row is not None and row[0] is None:
            # Older/manual tables may allow NULL paths. Preserve the path-only
            # COALESCE fallback, but never claim exact evidence for that row.
            cursor.close()
            cursor = conn.execute(
                "SELECT path,0 FROM images WHERE phash=? ORDER BY id LIMIT 1", (int(phash),),
            )
            row = cursor.fetchone()
        # A restore/replacement racing this lookup must never return a match
        # from a detached file. Treat it as a miss and retire the connection.
        if not owned and reader is not None and not reader.current():
            failed = True
            return None
        if row is None or row[0] is None:
            return None
        path = str(row[0])
        return (path, exact_only or bool(row[1])) if include_exact else path
    except Exception:
        failed = True
        return None
    finally:
        if cursor is not None:
            with suppress(sqlite3.Error):
                cursor.close()
        if owned:
            with suppress(sqlite3.Error):
                conn.close()
        elif failed and reader is not None:
            reader.close()


def same_pixels(first: str, second: str) -> bool:
    """Compare decoded frames after a perceptual-hash candidate match."""
    try:
        from PIL import Image, ImageChops

        with Image.open(first) as left, Image.open(second) as right:
            if left.size != right.size or left.mode != right.mode:
                return False
            if (os.environ.get("AUTOFIND_TILED_IMAGE_DEDUPE", "0") == "1"
                    and left.width * left.height > 1_000_000
                    and left.mode in {"RGB", "RGBA", "L", "LA", "P", "CMYK", "1"}):
                # Pixelwise mode conversion and RGBA subtraction are local:
                # bound three temporary frames to a tile rather than keeping
                # three 72 MiB buffers alive for an 18 MP screenshot.
                left.load()
                right.load()
                rows = max(1, 262144 // max(left.width, 1))
                for top in range(0, left.height, rows):
                    box = (0, top, left.width, min(top + rows, left.height))
                    delta = ImageChops.difference(
                        left.crop(box).convert("RGBA"), right.crop(box).convert("RGBA")
                    )
                    if delta.getbbox(alpha_only=False) is not None:
                        return False
                return True
            return ImageChops.difference(left.convert("RGBA"), right.convert("RGBA")).getbbox(alpha_only=False) is None
    except Exception:
        return False
