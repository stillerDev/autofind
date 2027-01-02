"""Optional packed Windows directory reader; policy and traversal stay in scanner."""

from __future__ import annotations

import ctypes as C
import hashlib
import os
import struct
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_DLL_DIR = Path(__file__).resolve().parent.parent / "native" / "scanner"
_RECORD = struct.Struct("<QQIHH")
DIRECTORY_ATTRIBUTE = 0x10
_ORDINARY = (
    0x1 | 0x2 | 0x4 | DIRECTORY_ATTRIBUTE | 0x20 | 0x80 | 0x100 | 0x200 | 0x800 | 0x2000 | 0x4000
)
_MAX_ROWS = 1_000_000
_MAX_BYTES = 96 * 1024**2
_EPOCH_TICKS = 116_444_736_000_000_000


class _View(C.Structure):
    _fields_ = [
        ("records", C.c_void_p),
        ("rows", C.c_size_t),
        ("names", C.c_void_p),
        ("names_len", C.c_size_t),
    ]


@lru_cache(maxsize=1)
def _load():
    if sys.platform != "win32" or C.sizeof(C.c_void_p) != 8:
        return None
    try:
        path = (_DLL_DIR / "af_scan.dll").resolve()
        expected = (_DLL_DIR / "af_scan.sha256").read_text(encoding="ascii").strip().lower()
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            return None
        lib = C.CDLL(str(path), winmode=0x1000 | 0x100)
        lib.af_scan_abi.argtypes = []
        lib.af_scan_abi.restype = C.c_uint32
        if lib.af_scan_abi() != 1:
            return None
        lib.af_scan_open.argtypes = [C.c_wchar_p]
        lib.af_scan_open.restype = C.c_void_p
        lib.af_scan_advance.argtypes = [C.c_void_p, C.c_uint32]
        lib.af_scan_advance.restype = C.c_int32
        lib.af_scan_view.argtypes = [C.c_void_p, C.POINTER(_View)]
        lib.af_scan_view.restype = C.c_int32
        lib.af_scan_close.argtypes = [C.c_void_p]
        lib.af_scan_close.restype = None
        return lib
    except (OSError, ValueError, UnicodeError, AttributeError):
        return None


def filetime_to_mtime(ticks: int) -> float:
    # CPython converts the split seconds-and-nanoseconds stat timestamp to
    # a float, not (ticks - epoch) * 1e-7 as one large floating operation.
    seconds, fraction = divmod(ticks - _EPOCH_TICKS, 10_000_000)
    return float(seconds) + (fraction * 100) * 1e-9


NativeRow = tuple[str, int, int, float]


@dataclass(frozen=True, slots=True)
class NativeDirectory:
    records: bytes
    names: bytes

    def valid(self, checkpoint: Callable[[], None] | None = None) -> bool:
        """Reject a malformed view before even the first filename is published."""
        if len(self.records) % _RECORD.size or len(self.records) // _RECORD.size > _MAX_ROWS:
            return False
        expect = block_start = 0

        def valid_names(end: int) -> bool:
            # Validate at most 64 contiguous names at once. Every row still
            # has its own UTF-8 start boundary checked below, so a malformed
            # native record cannot split a codepoint into two paths.
            raw = self.names[block_start:end]
            if any(c in raw for c in (b"\x00", b"/", b"\\", b":")):
                return False
            try:
                raw.decode("utf-8", errors="strict")
            except UnicodeError:
                return False
            return True

        for i, (_, _, offset, length, attrs) in enumerate(_RECORD.iter_unpack(self.records)):
            if checkpoint is not None and i % 64 == 0:
                checkpoint()
            if offset != expect or not length or attrs & ~_ORDINARY:
                return False
            expect += length
            if expect > len(self.names) or self.names[offset] & 0xC0 == 0x80:
                return False
            if length <= 2 and self.names[offset:expect] in (b".", b".."):
                return False
            if i % 64 == 63:
                if not valid_names(expect):
                    return False
                block_start = expect
        return expect == len(self.names) and valid_names(expect)

    def matches_prefix(
        self,
        prefix: Sequence[os.DirEntry[str]],
        checkpoint: Callable[[], None] | None,
    ) -> bool:
        """A second find cursor must agree with the retained legacy prefix."""
        rows = iter(self)
        for i, original in enumerate(prefix):
            if checkpoint is not None and i % 64 == 0:
                checkpoint()
            row = next(rows, None)
            if row is None or row[0] != original.name:
                return False
            try:
                # The Windows DirEntry already has ordinary find-data.
                # Never follow a changed symbolic link to validate metadata.
                stat = original.stat(follow_symlinks=False)
            except OSError:
                return False
            if (
                getattr(stat, "st_file_attributes", -1) != row[1]
                or stat.st_size != row[2]
                or stat.st_mtime != row[3]
            ):
                return False
        return True

    def has_manifest(
        self, filenames: tuple[str, ...] | frozenset[str], checkpoint: Callable[[], None] | None
    ) -> bool:
        ascii_names = {name.encode("ascii") for name in filenames if name.isascii()}
        for i, (_, _, offset, length, _) in enumerate(_RECORD.iter_unpack(self.records)):
            if checkpoint is not None and i % 64 == 0:
                checkpoint()
            raw = self.names[offset : offset + length]
            if raw.isascii():
                if raw.lower() in ascii_names:
                    return True
            elif raw.decode("utf-8").lower() in filenames:
                return True
        return False

    def __iter__(self) -> Iterator[NativeRow]:
        for size, stamp, offset, length, attrs in _RECORD.iter_unpack(self.records):
            name = self.names[offset : offset + length].decode("utf-8")
            yield name, attrs, size, filetime_to_mtime(stamp)


def list_directory(
    path: str, checkpoint: Callable[[], None] | None = None
) -> NativeDirectory | None:
    """Return all metadata, or None to consume the untouched Python iterator.

    Native find handles are closed on fallbacks, successful results and
    cancellation. Checkpoint errors deliberately propagate; do not convert
    a caller's cancellation into a new filesystem walk.
    """
    if "\0" in path:
        return None
    lib = _load()
    if lib is None:
        return None
    if checkpoint is not None:
        checkpoint()
    try:
        state = lib.af_scan_open(path)
    except (OSError, ValueError, UnicodeError, MemoryError):
        return None
    if not state:
        return None
    try:
        while True:
            if checkpoint is not None:
                checkpoint()
            try:
                status = lib.af_scan_advance(state, 64)
            except (OSError, ValueError, MemoryError):
                return None
            if status < 0:
                return None
            if status == 0:
                continue
            if status != 1:
                return None
            break
        view = _View()
        try:
            if lib.af_scan_view(state, C.byref(view)) != 1:
                return None
            n = view.rows * _RECORD.size
            if view.rows > _MAX_ROWS or n + view.names_len > _MAX_BYTES:
                return None
            if (n and not view.records) or (view.names_len and not view.names):
                return None
            records = C.string_at(view.records, n) if n else b""
            names = C.string_at(view.names, view.names_len) if view.names_len else b""
        except (OSError, ValueError, MemoryError):
            return None
    finally:
        lib.af_scan_close(state)
    listing = NativeDirectory(records, names)
    return listing if listing.valid(checkpoint) else None
