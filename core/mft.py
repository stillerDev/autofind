"""Instant name index from NTFS MFT/USN — the answer to Everything (plan 1.1).

Reading $MFT and the $J journal yields file names, sizes and timestamps without
opening a single file's contents, which is what makes a million names appear in
seconds instead of minutes. The content index fills in behind this one.

Windows-only, best-effort: a failure to open a volume (permissions, Volume
Shadow, non-NTFS) just means no seed. Every record is parsed defensively — a
malformed USN record is skipped, not fatal.
"""

from __future__ import annotations

import struct

from .importers import Entry

USN_HEADER = struct.Struct("<IHHqqqqIIIIHH")
USN_RECORD_V2_MIN = USN_HEADER.size
FILE_NAME_ATTRIBUTE = 0x30
FILETIME_EPOCH_DELTA = 11_644_473_600


def usn_time_to_unix(ticks: int) -> float:
    """Windows FILETIME (100 ns since 1601) → Unix seconds."""
    return ticks / 10_000_000.0 - FILETIME_EPOCH_DELTA


def parse_usn_record(blob: bytes) -> dict | None:
    """Decode one USN_RECORD_V2 into a {name, file_ref, parent_ref, usn, mtime}.

    Returns None on a short or malformed record; callers iterate a journal and
    skip those. Name offsets come from the record itself, never from a fixed
    guess: journal entries from different Windows versions differ in length.
    """
    if len(blob) < USN_RECORD_V2_MIN:
        return None
    try:
        (
            length, major, _minor, file_ref, parent_ref, usn, stamp,
            _reason, _source, _security, attributes, name_len, name_offset,
        ) = USN_HEADER.unpack_from(blob, 0)
    except struct.error:
        return None
    if major != 2 or length > len(blob) or length < USN_RECORD_V2_MIN:
        return None
    if name_offset < USN_RECORD_V2_MIN or name_len <= 0:
        return None
    end = name_offset + name_len
    if end > length:
        return None
    try:
        name = blob[name_offset:end].decode("utf-16le")
    except UnicodeDecodeError:
        return None
    # Directories carry FILE_ATTRIBUTE_DIRECTORY; only files seed the index.
    if attributes & 0x10:
        return None
    return {
        "name": name,
        "file_ref": int(file_ref),
        "parent_ref": int(parent_ref),
        "usn": int(usn),
        "mtime": usn_time_to_unix(stamp) if stamp else 0.0,
    }


def seed_from_records(records) -> list[Entry]:
    """Turn journal records carrying full paths into importer entries.

    The journal itself stores only names and parent reference numbers; the MFT
    walk resolves a reference into a full path before records reach here.
    """
    entries: list[Entry] = []
    for record in records:
        path = record.get("path")
        if not path:
            continue
        entries.append(
            Entry(
                path=str(path),
                size=int(record.get("size") or 0),
                mtime=float(record.get("mtime") or 0.0),
            )
        )
    return entries


def read_mft_names(volume: str, limit: int = 2_000_000) -> list[dict]:
    """Raw MFT name walk on Windows via DeviceIoControl FSCTL_GET_NTFS_FILE_RECORD.

    Kept separate from the record decoder so tests can exercise the decoder on
    synthetic bytes on any OS. On non-Windows systems this returns [] — the
    normal filesystem scanner is the fallback there.
    """
    if not volume or not str(volume).startswith(("\\\\.\\", "C:", "D:")):
        return []
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return []
    if not hasattr(ctypes, "windll"):
        return []

    drive = str(volume).rstrip("\\")
    if len(drive) == 2:
        drive += "\\"
    handle = ctypes.windll.kernel32.CreateFileW(
        f"\\\\.\\{drive}", 0, 0x1 | 0x2, None, 0x3, 0x80, None
    )
    if handle in (-1, None):
        return []
    try:
        records: list[dict] = []
        # FILE_RECORD_SEGMENT_HEADER layout: magic, LSN, seq, link count,
        # attrs offset, flags, used size, alloc size, base ref, next attr id.
        for reference in range(limit):
            buf = ctypes.create_string_buffer(4096)
            returned = wintypes.DWORD()
            ok = ctypes.windll.kernel32.DeviceIoControl(
                handle, 0x000900C8, ctypes.byref(ctypes.c_ulonglong(reference)),
                8, buf, len(buf), ctypes.byref(returned), None,
            )
            if not ok:
                continue
            raw = buf.raw[: returned.value]
            if len(raw) < 48 or raw[:4] != b"FILE":
                continue
            _magic, _lsn, _seq, _links, attrs_offset, _flags, used, _alloc, _base, _next = (
                struct.unpack_from("<IIHHIIHHIQH", raw, 0)
            )
            if attrs_offset + used > len(raw):
                continue
            offset = attrs_offset
            while offset + 16 <= used:
                attr_type, attr_len, nonresident, _name_len, _name_offset, _flags, _attr_id = (
                    struct.unpack_from("<IIBHHHH", raw, offset)
                )
                if attr_type == 0xFFFFFFFF or attr_len < 24:
                    break
                if attr_type == FILE_NAME_ATTRIBUTE and not nonresident:
                    value_offset = struct.unpack_from("<H", raw, offset + 20)[0]
                    start = offset + value_offset
                    if start + 66 <= len(raw):
                        parent_ref = struct.unpack_from("<Q", raw, start)[0]
                        stamp = struct.unpack_from("<Q", raw, start + 24)[0]
                        allocated = struct.unpack_from("<Q", raw, start + 32)[0]
                        real = struct.unpack_from("<Q", raw, start + 40)[0]
                        flags = struct.unpack_from("<I", raw, start + 56)[0]
                        name_length = raw[start + 64]
                        namespace = raw[start + 65]
                        name_start = start + 66
                        name_end = name_start + name_length * 2
                        if name_end <= min(offset + attr_len, len(raw)):
                            try:
                                name = raw[name_start:name_end].decode("utf-16le")
                            except UnicodeDecodeError:
                                name = ""
                            if name and not flags & 0x10 and namespace != 2:
                                records.append({
                                    "name": name,
                                    "file_ref": reference,
                                    "parent_ref": parent_ref & 0x0000FFFFFFFFFFFF,
                                    "size": real or allocated,
                                    "mtime": usn_time_to_unix(stamp),
                                })
                offset += attr_len
            if len(records) >= limit:
                break
        return records
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)
