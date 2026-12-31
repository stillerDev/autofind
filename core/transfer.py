"""Move a whole index between machines as one archive.

An index is more than `index.db`: the vector pack, the name-index sidecar and
the sealed BM25 sidecar live next to it, and an export that forgets them costs
the receiving machine a full rebuild of each. Everything travels in one zip
with a manifest that carries every entry's SHA-256, so an interrupted download
is caught before it can corrupt a working index.

The vault key is deliberately *not* in the archive. A sealed index without its
key is just ciphertext — which is exactly what an archive left in a shared
folder should be. `autofind seal status` on the receiving machine says what to
do next (copy vault.key over, or set AUTOFIND_PASSPHRASE for passphrase
vaults).

The database is snapshotted with SQLite's backup API, so a running app with a
hot WAL still exports a consistent copy; the live files are never opened for
writing by this module.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path

from .__version__ import __version__
from .store import SCHEMA_VERSION
from .vectors import hot_path, pack_path

BACKUP_LAST_FILE = "backup-last.json"
MANIFEST_NAME = "manifest.json"
DB_NAME = "index.db"
MAGIC = b"AFXP"  # archive marker, first line of the manifest
# Only the files an export can produce are allowed back in. An archive is
# attacker-supplied: a hand-made manifest with `vault.key` or `mcp_token`
# here would overwrite the user's secrets on import.
ALLOWED_ENTRY = re.compile(
    r"^index\.db(?:\.v\d+\.vec|\.v\d+\.hot|\.nameidx(?:\.[0-9a-fA-F]+\.bin)?|\.bm25seal)?$"
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
REQUIRED_MANIFEST_FIELDS = {
    "magic", "app", "schema", "exported_at", "sealed", "dim", "files",
    "chunks", "entries",
}
_HASH_CHUNK = 1 << 20
_MAX_MANIFEST_BYTES = 1 << 20


def sidecar_paths(db_path: str | Path) -> list[Path]:
    """Every live sidecar of this index: pack, hot delta, name index, BM25."""
    db_path = Path(db_path)
    candidates = [pack_path(db_path), hot_path(db_path), Path(str(db_path) + ".nameidx")]
    # The name index companion carries a content fingerprint in its name.
    try:
        candidates += list(db_path.parent.glob(db_path.name + ".nameidx.*.bin"))
    except OSError:
        pass
    candidates += [Path(str(db_path) + ".bm25seal")]
    return [p for p in candidates if p.is_file()]


def _entry_name(db_path: Path, source: Path) -> str:
    """The archive name of a sidecar, always relative to `index.db`.

    A custom-named database exports sidecars named after itself ("my.db.v4.vec");
    the receiving machine's index is always `index.db`, so the stem is
    normalised on the way in.
    """
    suffix = source.name[len(db_path.name):]
    return DB_NAME + suffix


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _snapshot(db_path: str | Path, dest: Path) -> dict:
    """A consistent copy of the database plus what the index contains."""
    # as_uri() percent-encodes '#', '?' and spaces; a raw f-string truncates the
    # path at those characters and silently opens the wrong (or no) database.
    db = Path(db_path)
    src = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()

    conn = sqlite3.connect(str(dest))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'sealed'"
        ).fetchone()
        dim_row = conn.execute("SELECT MAX(dim) FROM file_vectors").fetchone()
        return {
            "sealed": bool(row and row[0] == "1"),
            "dim": int(dim_row[0]) if dim_row and dim_row[0] else 0,
            "files": int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]),
            "chunks": int(conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]),
            "schema": int(conn.execute("PRAGMA user_version").fetchone()[0]),
        }
    finally:
        conn.close()


def export_index(db_path: str | Path, archive: str | Path) -> dict:
    """Write the index and its sidecars to a zip archive; returns the manifest."""
    db_path = Path(db_path)
    if not db_path.is_file():
        raise FileNotFoundError(f"no index at {db_path}")
    archive = Path(archive)
    sources = [db_path, *sidecar_paths(db_path),
               *(Path(str(db_path) + suffix) for suffix in ("-wal", "-shm", "-journal"))]
    sources.extend(db_path.parent.glob(db_path.name + ".bm25.*"))
    sources.extend(db_path.parent.glob(db_path.name + ".v*.vec"))
    sources.extend(db_path.parent.glob(db_path.name + ".v*.hot"))
    if any(archive.resolve() == source.resolve() or
           (archive.exists() and source.exists() and archive.samefile(source)) for source in sources):
        raise ValueError("archive must not overwrite the live index or its sidecars")
    archive.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="af-export-", dir=archive.parent) as tmp:
        snapshot = Path(tmp) / DB_NAME
        info = _snapshot(db_path, snapshot)
        manifest = {
            "magic": MAGIC.decode("ascii"),
            "app": __version__,
            "schema": SCHEMA_VERSION,
            "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            **info,
            "entries": {},
        }
        staged_archive = Path(tmp) / "archive.zip"
        with zipfile.ZipFile(staged_archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(snapshot, DB_NAME)
            manifest["entries"][DB_NAME] = _sha256(snapshot)
            for source in sidecar_paths(db_path):
                name = _entry_name(db_path, source)
                # Hash exactly the bytes written, even if a live sidecar changes.
                digest = hashlib.sha256()
                with source.open("rb") as reader, zf.open(name, "w", force_zip64=True) as writer:
                    for block in iter(lambda: reader.read(_HASH_CHUNK), b""):
                        writer.write(block)
                        digest.update(block)
                manifest["entries"][name] = digest.hexdigest()
            zf.writestr(MANIFEST_NAME, json.dumps(manifest, indent=2))
        staged_archive.replace(archive)
    return manifest


class BackupDestinationError(ValueError):
    """The selected backup destination already exists as a file."""


def default_backup_dir() -> Path:
    """Desktop, whether it is local, OneDrive-redirected or localised."""
    home = Path.home()
    onedrive = os.environ.get("OneDrive")
    if onedrive:
        candidate = Path(onedrive) / "Desktop"
        if candidate.is_dir():
            return candidate
    desktop = home / "Desktop"
    if desktop.is_dir():
        return desktop
    localized = home / "Рабочий стол"  # common on Russian Windows
    return localized if localized.is_dir() else desktop


def backup_status(db: Path, home: Path) -> dict:
    """Index presence and the bounded set of local backup archives."""
    try:
        size = db.stat().st_size if db.is_file() else 0
    except OSError:
        size = 0
    seen: set[str] = set()
    archives: list[dict] = []
    for folder in (home, default_backup_dir()):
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
            (home / BACKUP_LAST_FILE).read_text(encoding="utf-8")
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
    return {
        "db": str(db),
        "exists": db.is_file(),
        "bytes": size,
        "home": str(home),
        "last": last,
        "archives": archives[:40],
    }

def create_backup(db_path: Path, home: Path, destination: Path) -> dict:
    """Snapshot the index and record the most recent UI backup."""
    if destination.exists() and not destination.is_dir():
        raise BackupDestinationError("destination is not a directory")
    destination.mkdir(parents=True, exist_ok=True)
    archive = destination / (
        f"autofind-backup-{time.strftime('%Y%m%d-%H%M%S')}"
        f"-{secrets.token_hex(2)}.zip"
    )
    manifest = export_index(db_path, archive)
    archive_size = archive.stat().st_size
    try:
        pointer = home / BACKUP_LAST_FILE
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text(json.dumps({
            "archive": str(archive), "bytes": archive_size, "at": time.time(),
        }), encoding="utf-8")
    except OSError:
        pass  # the archive exists; a missing pointer only hides a status hint
    return {
        "archive": str(archive),
        "bytes": archive_size,
        "entries": len(manifest.get("entries", {})),
        "files": manifest.get("files", 0),
        "chunks": manifest.get("chunks", 0),
        "sealed": bool(manifest.get("sealed")),
    }


def _verify(zip_path: Path) -> dict:
    """Open the archive and check every entry against the manifest hashes."""
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError(f"{zip_path} is not an AutoFind archive: {exc}") from exc
    with zf:
        members = zf.infolist()
        member_names = [info.filename for info in members]
        names = set(member_names)
        if len(member_names) != len(names):
            raise ValueError(f"{zip_path} contains duplicate entry names")
        if MANIFEST_NAME not in names or DB_NAME not in names:
            raise ValueError(f"{zip_path} does not look like an index archive")
        manifest_info = zf.getinfo(MANIFEST_NAME)
        if manifest_info.file_size > _MAX_MANIFEST_BYTES:
            raise ValueError("archive manifest is too large")
        try:
            manifest = json.loads(zf.read(MANIFEST_NAME).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, zipfile.BadZipFile) as exc:
            raise ValueError("archive manifest is malformed") from exc
        if not isinstance(manifest, dict) or not REQUIRED_MANIFEST_FIELDS <= manifest.keys():
            raise ValueError("archive manifest is missing required fields")
        if manifest.get("magic") != MAGIC.decode("ascii"):
            raise ValueError(f"{zip_path} is not an AutoFind index archive")
        if not isinstance(manifest["app"], str) or not manifest["app"]:
            raise ValueError("archive manifest has an invalid app field")
        if (
            isinstance(manifest["schema"], bool)
            or not isinstance(manifest["schema"], int)
            or manifest["schema"] < 0
        ):
            raise ValueError("archive manifest has an invalid schema field")
        if not isinstance(manifest["sealed"], bool):
            raise ValueError("archive manifest has an invalid sealed field")
        for field in ("dim", "files", "chunks"):
            if (
                isinstance(manifest[field], bool)
                or not isinstance(manifest[field], int)
                or manifest[field] < 0
            ):
                raise ValueError(f"archive manifest has an invalid {field} field")
        if not isinstance(manifest["exported_at"], str):
            raise ValueError("archive manifest has an invalid exported_at field")
        try:
            datetime.fromisoformat(manifest["exported_at"])
        except ValueError as exc:
            raise ValueError("archive manifest has an invalid exported_at field") from exc
        entries = manifest["entries"]
        if not isinstance(entries, dict) or DB_NAME not in entries:
            raise ValueError("archive manifest entries must include index.db")
        if names != set(entries) | {MANIFEST_NAME}:
            raise ValueError("archive contents do not match manifest entries")
        for name, digest in entries.items():
            if not isinstance(name, str) or not ALLOWED_ENTRY.fullmatch(name):
                raise ValueError(f"archive entry is not an index file: {name}")
            if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
                raise ValueError(f"archive entry has an invalid SHA-256: {name}")
            actual_hash = hashlib.sha256()
            try:
                with zf.open(name) as handle:
                    for block in iter(lambda: handle.read(_HASH_CHUNK), b""):
                        actual_hash.update(block)
            except (OSError, EOFError, RuntimeError, zipfile.BadZipFile) as exc:
                raise ValueError(f"{name} is corrupt; re-export the index") from exc
            actual = actual_hash.hexdigest()
            if actual != digest:
                raise ValueError(
                    f"{name} is corrupt (sha256 mismatch); re-export the index"
                )
        return manifest


def import_index(archive: str | Path, home: str | Path, force: bool = False) -> dict:
    """Unpack a verified archive into `home`; returns the manifest.

    An existing index is never clobbered silently: the call refuses until
    `force` is set, and then keeps the old files as `<db>.import-backup/`.
    """
    archive = Path(archive)
    home = Path(home)
    manifest = _verify(archive)
    if manifest.get("schema", SCHEMA_VERSION) > SCHEMA_VERSION:
        raise ValueError(
            f"the archive was made by a newer AutoFind "
            f"(schema {manifest['schema']} > {SCHEMA_VERSION}); update this app first"
        )

    db_path = home / "index.db"
    if db_path.exists() and not force:
        raise FileExistsError(
            f"an index already exists at {db_path}; pass --force to replace it"
        )
    home.mkdir(parents=True, exist_ok=True)
    # Stage and re-check every byte before moving any live files. This protects
    # the current index from disk-full, I/O errors, or a changing ZIP archive.
    with tempfile.TemporaryDirectory(prefix=".import-", dir=home) as tmp:
        staged = Path(tmp)
        with zipfile.ZipFile(archive) as zf:
            for name, digest in manifest["entries"].items():
                target = staged / name
                if target.parent.resolve() != staged.resolve():
                    raise ValueError(f"unsafe entry name in archive: {name}")
                zf.extract(name, staged)
                if _sha256(target) != digest:
                    raise ValueError(f"{name} changed during import")
        try:
            conn = sqlite3.connect((staged / DB_NAME).resolve().as_uri() + "?mode=ro", uri=True)
            try:
                if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError("archive database is corrupt")
                # Manifest hashes prove bytes survived transport, not that the
                # manifest describes those bytes. Never replace a live index
                # with a future schema or report false encryption/count state.
                actual_schema = int(conn.execute("PRAGMA user_version").fetchone()[0])
                if actual_schema > SCHEMA_VERSION or actual_schema != manifest["schema"]:
                    raise ValueError("archive database schema does not match the supported manifest schema")
                row = conn.execute("SELECT value FROM meta WHERE key = 'sealed'").fetchone()
                if row is not None and row[0] not in ("0", "1"):
                    raise ValueError("archive database has invalid sealed metadata")
                actual = {
                    "sealed": bool(row and row[0] == "1"),
                    "files": int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]),
                    "chunks": int(conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]),
                }
                # Current schema requires file_vectors. Older supported
                # editions may predate this table, so only verify its width
                # when available in their archived representation.
                has_file_vectors = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='file_vectors'"
                ).fetchone()
                if has_file_vectors is not None or actual_schema >= 9:
                    dim = conn.execute("SELECT MAX(dim) FROM file_vectors").fetchone()[0]
                    actual["dim"] = int(dim or 0)
                for field, value in actual.items():
                    if manifest[field] != value:
                        raise ValueError(f"archive database {field} does not match its manifest")
            finally:
                conn.close()
        except sqlite3.DatabaseError as exc:
            raise ValueError("archive database is not a valid AutoFind index") from exc

        # Never overwrite an earlier import backup; sidecars may remain even
        # when the database itself has disappeared.
        stale = [*sidecar_paths(db_path), db_path, Path(str(db_path) + "-wal"),
                 Path(str(db_path) + "-shm"), Path(str(db_path) + "-journal")]
        stale += list(home.glob(db_path.name + ".bm25.*"))
        stale += list(home.glob(db_path.name + ".v*.vec"))
        stale += list(home.glob(db_path.name + ".v*.hot"))
        stale += [home / name for name in manifest["entries"]]
        old = list(dict.fromkeys(path for path in stale if path.is_file()))
        # Recheck after staging so a concurrent creation is not clobbered.
        if db_path.exists() and not force:
            raise FileExistsError(f"an index already exists at {db_path}; pass --force to replace it")
        backup = home / "import-backup"
        if old:
            if backup.exists():
                backup = home / f"import-backup-{secrets.token_hex(6)}"
            backup.mkdir()
        moved: list[Path] = []
        installed: list[Path] = []
        try:
            for existing in old:
                existing.replace(backup / existing.name)
                moved.append(existing)
            for name in manifest["entries"]:
                target = home / name
                (staged / name).replace(target)
                installed.append(target)
        except OSError:
            # Restore the original index if installation fails part way through.
            for target in reversed(installed):
                target.unlink()
            for target in reversed(moved):
                (backup / target.name).replace(target)
            raise
    return manifest


def import_status(manifest: dict) -> str:
    """One human line about what arrived and what it needs."""
    lines = [
        f"index imported: {manifest.get('files', 0)} files, "
        f"{manifest.get('chunks', 0)} chunks, schema {manifest.get('schema')}"
    ]
    if manifest.get("sealed"):
        lines.append(
            "the index is sealed: copy vault.key to the same folder (or set "
            "AUTOFIND_PASSPHRASE for passphrase vaults) or content stays unreadable"
        )
    return " | ".join(lines)
