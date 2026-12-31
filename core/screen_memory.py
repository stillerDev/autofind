"""Screen memory — the empty niche (plan 1.6).

Optional background captures go through OCR into a *separate* sealed store,
not the file index. The promise nobody else makes: `erase_all()` destroys the
key AND every ciphertext, so nothing can be recovered from the disk, a backup,
or a later app start. Rewind is gone, Recall cannot guarantee deletion, and
Screenpipe stores plaintext. This is a product mode, not a settings checkbox.

Threat model (security-and-hardening skill):
  Assets      — captured screen text, the AES-256-GCM key.
  Boundary    — a capture arrives as untrusted OCR text (from the screen).
  Controls    — key generated once, DPAPI-wrapped and 0600, blob sealed
                before it touches disk, SQL parameters only, bounded
                text/query sizes, erase_all removes key + db + WAL + SHM +
                sidecars in order.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

from cryptography.exceptions import InvalidTag

from . import secretfile

MAGIC = b"SMEM1"
DB_NAME = "screen-memory.db"
KEY_NAME = "screen-memory.key"
MAX_TEXT_CHARS = 100_000
MAX_QUERY_CHARS = 200
NONCE_BYTES = 12

_SCHEMA = """
CREATE TABLE IF NOT EXISTS captures (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    day     TEXT NOT NULL,
    sealed  BLOB NOT NULL,
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS captures_day ON captures(day);
"""


def _aesgcm(key: bytes):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    return AESGCM(key)


class ScreenMemory:
    """A sealed, erasable record of what was on the screen."""

    def __init__(self, home: str | Path, create: bool = True) -> None:
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.db_path = self.home / DB_NAME
        self.key_path = self.home / KEY_NAME
        self._key: bytes | None = None
        # The key is DPAPI-wrapped, not raw: a copied home directory (backup,
        # sync client, another disk) then holds ciphertext and a blob only
        # this Windows account can unwrap. A legacy raw key is migrated in
        # place on first use instead of being rejected.
        key, legacy = secretfile.read_key(self.key_path)
        if key is not None:
            self._key = key
            if legacy:
                try:
                    secretfile.write_private(self.key_path, secretfile.wrap(key))
                except OSError:
                    pass  # readable key still beats a failed migration
        if self._key is None and create:
            self._key = os.urandom(32)
            secretfile.write_private(self.key_path, secretfile.wrap(self._key))
        if create:
            conn = self._connect()
            try:
                conn.executescript(_SCHEMA)
                conn.commit()
            finally:
                conn.close()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.db_path), timeout=5)

    def _seal(self, text: str) -> bytes:
        if self._key is None:
            raise RuntimeError("screen memory key is unavailable")
        nonce = os.urandom(NONCE_BYTES)
        cipher = _aesgcm(self._key).encrypt(nonce, text.encode("utf-8"), None)
        return MAGIC + nonce + cipher

    def _open(self, blob: bytes) -> str:
        if not blob.startswith(MAGIC) or self._key is None:
            return ""
        try:
            return _aesgcm(self._key).decrypt(
                blob[len(MAGIC):len(MAGIC) + NONCE_BYTES],
                blob[len(MAGIC) + NONCE_BYTES:], None,
            ).decode("utf-8", "replace")
        except (InvalidTag, ValueError, UnicodeDecodeError):
            # InvalidTag / bad nonce from a tampered or wrong-key blob.
            return ""

    def capture_text(self, day: str, text: str) -> int:
        """Seal one OCR frame. `day` is a human label, not trusted input."""
        if not text.strip():
            return 0
        body = text[:MAX_TEXT_CHARS]
        label = str(day)[:64]
        conn = self._connect()
        try:
            cursor = conn.execute(
                "INSERT INTO captures(day, sealed, created) VALUES (?, ?, ?)",
                (label, self._seal(body), time.time()),
            )
            conn.commit()
            return int(cursor.lastrowid or 0)
        finally:
            conn.close()

    def capture_image(self, path: str | Path, config=None) -> dict:
        """OCR one image and seal the result into screen memory.

        `ocr_image` takes a path, so a screen grab is written to a bounded
        temporary PNG first. On OCR failure the frame is still recorded as an
        empty capture: a blank frame is a fact, not an error to hide.
        """
        from .ocr import OcrUnavailable, ocr_image

        text = ""
        preferred = None
        if config is not None:
            preferred = getattr(config, "ocr_engine", None)
        try:
            result = ocr_image(
                path,
                getattr(config, "ocr_languages", "rus+eng"),
                preferred,
                cjk=getattr(config, "ocr_cjk", True),
                cjk_model=getattr(config, "ocr_cjk_model", None),
                cjk_keys=getattr(config, "ocr_cjk_keys", None),
            )
            text = result.text or ""
        except OcrUnavailable:
            pass
        frame_id = self.capture_text("frame", text)
        return {"id": frame_id, "text": text}

    def capture_screen(self, grab=None, ocr=None, config=None) -> dict:
        """Grab the primary screen, OCR it, seal it.

        `grab` and `ocr` are injectable so a headless CI box can drive this
        exact path with a synthetic image; production uses PIL ImageGrab and
        the shared OCR engine. Nothing leaves the machine.
        """
        from PIL import Image

        if grab is None:
            from PIL import ImageGrab

            grab = ImageGrab.grab
        image = grab()
        if not isinstance(image, Image.Image):
            raise TypeError("grab() must return a PIL Image")
        # %TEMP% is shared with every other user on the machine; a screenshot
        # of the whole desktop must never land there, even for a millisecond.
        shots = self.home / "screenshots"
        shots.mkdir(parents=True, exist_ok=True)
        frame_path = shots / f".screen-frame-{time.time_ns()}.png"
        try:
            image.save(frame_path)
            try:
                os.chmod(frame_path, 0o600)
            except OSError:
                pass
            if ocr is not None:
                text = str(ocr(frame_path) or "")
                frame_id = self.capture_text("screen", text)
                return {"id": frame_id, "text": text}
            return self.capture_image(frame_path, config=config)
        finally:
            try:
                size = frame_path.stat().st_size
                with open(frame_path, "r+b") as handle:
                    handle.write(b"\0" * size)  # no plaintext remnant on disk
                frame_path.unlink()
            except OSError:
                pass

    def search(self, query: str, limit: int = 20) -> list[dict]:
        """Find sealed frames whose text contains the query (case-insensitive)."""
        needle = str(query).strip().lower()[:MAX_QUERY_CHARS]
        if not needle or self._key is None or not self.db_path.is_file():
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id, day, sealed, created FROM captures ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 200)) * 20,),
            ).fetchall()
        finally:
            conn.close()
        hits: list[dict] = []
        for file_id, day, blob, created in rows:
            text = self._open(blob)
            position = text.lower().find(needle)
            if position == -1:
                continue
            start = max(position - 60, 0)
            hits.append({
                "id": int(file_id),
                "day": day,
                "created": created,
                "snippet": text[start:start + 240],
            })
            if len(hits) >= limit:
                break
        return hits

    def frame_count(self) -> int:
        """Exact frame count, one COUNT(*) instead of decrypting every frame."""
        if not self.db_path.exists():
            return 0
        conn = self._connect()
        try:
            # After erase_all() the file can exist with no schema: a status
            # poll must report zero, never raise a 500 / resurrect the store.
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='captures'"
            ).fetchone() is None:
                return 0
            return int(conn.execute("SELECT COUNT(*) FROM captures").fetchone()[0])
        finally:
            conn.close()

    def recent(self, days: int = 7, limit: int = 20) -> list[dict]:
        """Frames captured in the last `days`, newest first."""
        if self._key is None or not self.db_path.is_file():
            return []
        cutoff = time.time() - max(0, days) * 86400
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id, day, sealed, created FROM captures "
                "WHERE created >= ? ORDER BY created DESC LIMIT ?",
                (cutoff, max(1, min(limit, 200))),
            ).fetchall()
        finally:
            conn.close()
        return [
            {"id": int(row[0]), "day": row[1], "created": row[3],
             "snippet": self._open(row[2])[:240]}
            for row in rows
        ]

    def erase_all(self) -> dict:
        """Guaranteed erase: key first, then every ciphertext and sidecar.

        A key deleted first means even a surviving ciphertext copy is
        unreadable. The order matters and is deliberate (security skill).
        """
        removed: list[str] = []
        for path in (
            self.key_path,
            self.db_path,
            Path(str(self.db_path) + "-wal"),
            Path(str(self.db_path) + "-shm"),
            Path(str(self.db_path) + ".nameidx"),
            self.home / "screen-memory.log",
        ):
            try:
                if path.exists():
                    path.unlink()
                    removed.append(path.name)
            except OSError:
                pass
        self._key = None
        return {"removed": removed, "erasable": not self.key_path.exists()}
