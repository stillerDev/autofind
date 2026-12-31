"""Read-only duplicate lookup and exact-pixel comparison for image workers."""

from __future__ import annotations

from pathlib import Path


def find_twin_image(db_path: Path, digest: str | bytes, phash: int, *, exact_only: bool = False) -> str | None:
    """Find an image matching the digest first, then the perceptual hash.

    Workers open their own short-lived read-only connection; they never share
    or write through the parent process's Store connection.
    """
    import sqlite3

    try:
        uri = f"file:{Path(db_path).as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2)
    except Exception:
        return None
    try:
        if exact_only:
            row = conn.execute("SELECT path FROM images WHERE sha256 = ? ORDER BY id LIMIT 1", (digest,)).fetchone()
        else:
            row = conn.execute(
                "SELECT path FROM images WHERE sha256 = ? OR phash = ? "
                "ORDER BY CASE WHEN sha256 = ? THEN 0 ELSE 1 END, id LIMIT 1",
                (digest, int(phash), digest),
            ).fetchone()
        return str(row[0]) if row else None
    except Exception:
        return None
    finally:
        conn.close()


def same_pixels(first: str, second: str) -> bool:
    """Compare decoded frames after a perceptual-hash candidate match."""
    try:
        from PIL import Image, ImageChops

        with Image.open(first) as left, Image.open(second) as right:
            if left.size != right.size or left.mode != right.mode:
                return False
            return ImageChops.difference(left.convert("RGBA"), right.convert("RGBA")).getbbox(alpha_only=False) is None
    except Exception:
        return False
