"""Text from archives, using only the standard library.

An archive is a container, not a document: what the index wants is the text
inside it, labelled with the entry it came from. The extraction is deliberately
bounded — entry count, per-entry bytes and total bytes — because a zip is also
the easiest way to hand an indexer a decompression bomb.
"""

from __future__ import annotations

import bz2
import gzip
import lzma
import os
import sys
import tarfile
import zipfile
from collections.abc import Callable
from itertools import islice
from pathlib import Path
from typing import BinaryIO, cast

MAX_ENTRIES = 400
MAX_ENTRY_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024

TEXTUAL = {
    ".txt", ".md", ".markdown", ".rst", ".log", ".csv", ".tsv", ".json",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".xml", ".html", ".htm",
    ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt",
    ".c", ".h", ".cpp", ".hpp", ".cs", ".rb", ".php", ".sh", ".bash", ".ps1",
    ".sql", ".css", ".scss", ".lua", ".swift", ".tex", ".eml",
}


def _textual(name: str) -> bool:
    # Most archive entries are ordinary POSIX member names. Avoid building a
    # pathlib object per member; keep platform Path semantics for unusual
    # anchors, Windows separators, hidden names and trailing path components.
    if type(name) is str and "\\" not in name and ":" not in name and not name.startswith("//"):
        base = name.rsplit("/", 1)[-1]
        if base and not base.startswith("."):
            dot = base.rfind(".")
            return dot > 0 and base[dot:].lower() in TEXTUAL
    return Path(name).suffix.lower() in TEXTUAL


def _decode(data: bytes) -> str | None:
    if not data or b"\x00" in data[:4096]:
        return None
    for encoding in ("utf-8", "cp1251", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def _append(parts: list[str], label: str, text: str | None, budget: list[int]) -> None:
    if not text:
        return
    block = f"=== {label} ===\n{text}"
    if budget[0] - len(block) < 0:
        block = block[: max(0, budget[0])]
    parts.append(block)
    budget[0] -= len(block)


def extract_zip(path: str | Path, max_bytes: int = MAX_TOTAL_BYTES) -> str:
    parts: list[str] = []
    budget = [int(max_bytes)]
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist()[:MAX_ENTRIES]:
            if budget[0] <= 0:
                break
            if info.is_dir() or info.file_size > MAX_ENTRY_BYTES:
                continue
            if not _textual(info.filename):
                continue
            try:
                data = archive.read(info)
            except (OSError, RuntimeError, zipfile.BadZipFile):
                continue
            _append(parts, info.filename, _decode(data), budget)
    return "\n\n".join(parts)


def extract_tar(path: str | Path, max_bytes: int = MAX_TOTAL_BYTES) -> str:
    parts: list[str] = []
    budget = [int(max_bytes)]
    bounded = os.environ.get("AUTOFIND_BOUNDED_TAR_MEMBERS", "0") == "1" and MAX_ENTRIES >= 0
    try:
        if bounded and sys.version_info >= (3, 13):
            try:
                # Python 3.13's public stream option retains no member cache.
                archive = tarfile.open(path, "r:*", stream=True)
            except TypeError:
                archive = tarfile.open(path, "r:*")
                bounded = False  # Older runtimes use the established path.
        else:
            archive = tarfile.open(path, "r:*")
            bounded = False
    except (OSError, tarfile.TarError):
        return ""
    with archive:
        if bounded and getattr(archive, "stream", False):
            iterator = iter(archive)
            members = list(islice(iterator, MAX_ENTRIES))
            # Validate the remaining headers as getmembers() used to. Keep
            # only the prefix, so corruption handling and member order stay
            # unchanged while metadata stops growing with archive size.
            for _ in iterator:
                pass
        else:
            members = archive.getmembers()[:MAX_ENTRIES]
        for info in members:
            if budget[0] <= 0:
                break
            if not info.isreg() or info.size > MAX_ENTRY_BYTES:
                continue
            if not _textual(info.name):
                continue
            handle = archive.extractfile(info)
            if handle is None:
                continue
            try:
                # A tar holds up to MAX_ENTRIES members; an unclosed extractfile
                # handle per member leaks until the archive object is collected.
                with handle:
                    # ExFileObject is already bounded to this member's logical
                    # size. Avoid a 2 MiB read allocation for every tiny entry.
                    # Preserve the old bounded read for malformed negative sizes.
                    data = handle.read(info.size if info.size >= 0 else MAX_ENTRY_BYTES)
            except OSError:
                continue
            _append(parts, info.name, _decode(data), budget)
    return "\n\n".join(parts)


def extract_single(path: str | Path, max_bytes: int = MAX_TOTAL_BYTES) -> str:
    """A `.gz`/`.bz2`/`.xz` that is not a tar: one stream, decoded as text."""
    suffix = Path(path).suffix.lower()
    opener = cast(
        Callable[..., BinaryIO] | None,
        {".gz": gzip.open, ".bz2": bz2.open, ".xz": lzma.open}.get(suffix),
    )
    if opener is None:
        return ""
    try:
        with opener(path, "rb") as handle:
            cap = min(int(max_bytes), MAX_ENTRY_BYTES)
            # A compressed log may inflate to only a few bytes. Probe with a
            # modest buffer, then read the same remaining cap if it fills.
            first = min(cap, 64 * 1024)
            data = handle.read(first)
            if len(data) == first and first < cap:
                data += handle.read(cap - len(data))
    except (OSError, EOFError, lzma.LZMAError):
        return ""
    text = _decode(data)
    if text is None:
        return ""
    name = Path(path).stem
    return f"=== {name} ===\n{text}"


def extract_archive(path: str | Path, max_bytes: int = MAX_TOTAL_BYTES) -> str:
    suffix = Path(path).suffix.lower()
    if suffix == ".zip":
        return extract_zip(path, max_bytes)
    if suffix in (".tar", ".tgz", ".tbz2", ".txz", ".tar"):
        return extract_tar(path, max_bytes)
    # `.tgz` and friends are tar files whose *name* says so; tarfile's "r:*"
    # mode also opens a bare `.tar` with compression, so try it before treating
    # the stream as a single document.
    if zipfile.is_zipfile(path):
        return extract_zip(path, max_bytes)
    if tarfile.is_tarfile(path):
        return extract_tar(path, max_bytes)
    return extract_single(path, max_bytes)
