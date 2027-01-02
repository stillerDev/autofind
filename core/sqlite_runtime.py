"""Explicit, fail-closed app-local SQLite runtime for the Windows CPython R&D build.

Do not import sqlite3 here until the DLL is verified and loaded. The normal
application (including all existing packaged/install paths) never executes
this module unless the user chooses the opt-in flag.
"""
from __future__ import annotations

import ctypes as C
import hashlib
import platform
import sys
from pathlib import Path

_VERSION = "3.55.0"
_SOURCE_ID = "2026-12-07 14:18:39 c63252be05c68d554991a6c822b67595ea358916c16f2c27d1c611000e56a985"
_DLL_SHA256 = "1f6993a4eb45403b6bf7145a1f08193634aea21b69b84ee8ce5ce2861e7ac94d"
_ROOT = Path(__file__).resolve().parent.parent
_DLL_DIR = _ROOT / "native" / "sqlite-runtime"
_LIBRARY: C.CDLL | None = None


def _module_path() -> tuple[int, Path] | None:
    """Return the loaded sqlite3.dll's handle and actual path, not a search hint."""
    kernel = C.WinDLL("kernel32", use_last_error=True)
    get_handle = kernel.GetModuleHandleW
    get_handle.argtypes = [C.c_wchar_p]
    get_handle.restype = C.c_void_p
    get_filename = kernel.GetModuleFileNameW
    get_filename.argtypes = [C.c_void_p, C.POINTER(C.c_wchar), C.c_uint32]
    get_filename.restype = C.c_uint32
    handle = get_handle("sqlite3.dll")
    if handle is None:
        return None
    buffer = C.create_unicode_buffer(32768)
    length = get_filename(handle, buffer, len(buffer))
    if not length or length >= len(buffer):
        raise OSError("cannot identify the loaded SQLite DLL")
    return int(handle), Path(buffer.value).resolve()


def _verified_dll() -> Path:
    directory = _DLL_DIR.resolve(strict=True)
    path = (directory / "sqlite3.dll").resolve(strict=True)
    if directory != _DLL_DIR or path.parent != directory or path.name != "sqlite3.dll":
        raise RuntimeError("SQLite DLL does not reside in the app-local runtime folder")
    if path.stat().st_size != 3_589_632:
        raise RuntimeError("app-local SQLite binary size mismatch")
    with path.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != _DLL_SHA256:
            raise RuntimeError("app-local SQLite binary checksum mismatch")
    return path


def _verify_sqlite() -> None:
    # Called only after proving how Windows resolved sqlite3.dll. An in-memory
    # database exercises the exact SQLite C API used by the stock _sqlite3.pyd.
    import sqlite3

    if sqlite3.sqlite_version != _VERSION or sqlite3.threadsafety != 3:
        raise RuntimeError("Python sqlite3 is not using the expected serialized runtime")
    conn = sqlite3.connect(":memory:")
    try:
        if conn.execute("SELECT sqlite_version(), sqlite_source_id()").fetchone() != (_VERSION, _SOURCE_ID):
            raise RuntimeError("Python connection did not use the verified SQLite source")
        options = {row[0] for row in conn.execute("PRAGMA compile_options")}
        required = {
            "THREADSAFE=1", "ENABLE_FTS3", "ENABLE_FTS5", "ENABLE_MATH_FUNCTIONS",
            "ENABLE_RTREE", "DEFAULT_AUTOVACUUM", "DEFAULT_PAGE_SIZE=4096",
            "DEFAULT_WAL_AUTOCHECKPOINT=1000", "DEFAULT_MMAP_SIZE=0",
        }
        if not required.issubset(options):
            raise RuntimeError(f"SQLite compile features missing: {sorted(required - options)}")
        # FTS4 is operational in upstream builds that expose ENABLE_FTS3
        # without an additional ENABLE_FTS4 compile-option string.
        for mode in ("fts3", "fts4", "fts5"):
            conn.execute(f"CREATE VIRTUAL TABLE {mode}_probe USING {mode}(text)")
            conn.execute(f"INSERT INTO {mode}_probe VALUES('synthetic runtime probe')")
            if conn.execute(f"SELECT text FROM {mode}_probe WHERE {mode}_probe MATCH 'runtime'").fetchone() != ("synthetic runtime probe",):
                raise RuntimeError(f"SQLite runtime {mode} functional probe failed")
        conn.execute("CREATE VIRTUAL TABLE rtree_probe USING rtree(id,minx,maxx)")
        if conn.execute("SELECT sqrt(4),log(10)").fetchone() != (2.0, 1.0):
            raise RuntimeError("SQLite math functions unavailable")
    finally:
        conn.close()


def _activate() -> None:
    global _LIBRARY
    if _LIBRARY is not None:
        return
    if (sys.platform != "win32" or sys.implementation.name != "cpython"
            or sys.version_info[:2] != (3, 13) or C.sizeof(C.c_void_p) != 8
            or platform.machine().lower() not in ("amd64", "x86_64")
            or getattr(sys, "frozen", False)):
        raise RuntimeError("app-local SQLite is validated only for Windows x64 CPython 3.13 (unfrozen)")
    # A different database runtime might already be loaded by another package,
    # even when sqlite3 itself has not yet been imported. Never load a second
    # basename and guess which one the extension will bind to.
    if "sqlite3" in sys.modules or "_sqlite3" in sys.modules or _module_path() is not None:
        raise RuntimeError("SQLite is already loaded; start a fresh AutoFind process")
    path = _verified_dll()
    library = C.CDLL(str(path), winmode=0x1000 | 0x100)
    if _module_path() != (library._handle, path):
        raise RuntimeError("Windows did not load the app-local SQLite runtime")
    library.sqlite3_libversion.argtypes = []
    library.sqlite3_libversion.restype = C.c_char_p
    library.sqlite3_sourceid.argtypes = []
    library.sqlite3_sourceid.restype = C.c_char_p
    if (library.sqlite3_libversion().decode("ascii") != _VERSION
            or library.sqlite3_sourceid().decode("ascii") != _SOURCE_ID):
        raise RuntimeError("SQLite DLL version/source differs from the verified release")
    # Keep the library alive for the lifetime of the process, including
    # connections created by sqlite3, extensions, and background threads.
    _LIBRARY = library
    try:
        _verify_sqlite()
        if _module_path() != (library._handle, path):
            raise RuntimeError("Python imported a different SQLite DLL")
    except BaseException:
        _LIBRARY = None
        raise


def activate() -> None:
    """Refuse invalid opt-in instead of silently claiming patched SQLite."""
    try:
        _activate()
    except Exception as exc:
        # The loading process may already have mapped the DLL. Do not retry
        # activation/fallback within that process or try opening a user DB.
        raise RuntimeError(
            f"AUTOFIND_LOCAL_SQLITE=1 refused: {exc}. "
            "Unset AUTOFIND_LOCAL_SQLITE and start a fresh process to use Python's original SQLite."
        ) from exc
