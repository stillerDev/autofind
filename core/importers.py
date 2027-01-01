"""Seed the index from other tools' file lists (Everything, Listary).

A file list from another search tool is a gift: it names hundreds of
thousands of paths with sizes and mtimes, none of which AutoFind needs to
re-crawl to make name search work. Two formats are read, both best-effort:

- **EFU** (Everything's "Export → EFU"): CSV with a
  ``Filename,Size,Date Modified,Date Created,Attributes`` header, dates in
  Windows FILETIME (100 ns ticks since 1601-01-01).
- **Listary**: its exported list is plain text, one absolute path per line
  (the tool has no documented interchange format, so anything that looks
  like a path is accepted).

Seeded rows carry an empty `sha256`: they have names, sizes and dates, but
no content yet. A later normal index run sees the file unchanged and only
then extracts text — the seed just makes the name layer instantly useful.
"""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Generator, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .scanner import kind_for

# Windows FILETIME epoch is 1601-01-01; Unix is 1970-01-01. The difference
# is 11 644 473 600 seconds.
FILETIME_EPOCH_DELTA = 11_644_473_600

# A config path typed by a user may land on a log or a database. Reading it
# whole would stall the import, so new readers have a hard ceiling.
MAX_CONFIG_BYTES = 4 * 1024 * 1024


def _config_within_budget(path: Path, max_bytes: int = MAX_CONFIG_BYTES) -> bool:
    try:
        return path.stat().st_size <= max_bytes
    except OSError:
        return False


def _read_text_bounded(path: Path, max_bytes: int = MAX_CONFIG_BYTES) -> str:
    if not _config_within_budget(path, max_bytes):
        return ""
    return path.read_text(encoding="utf-8", errors="replace")

PATH_RE = re.compile(r"^[a-zA-Z]:\\[^\"|<>?\*\r\n]+$")


@dataclass(slots=True)
class Entry:
    path: str
    size: int
    mtime: float


def filetime_to_unix(ticks: int) -> float:
    """NTFS FILETIME ticks (100 ns since 1601) → Unix seconds."""
    return ticks / 10_000_000.0 - FILETIME_EPOCH_DELTA


def _efu_field(name: str) -> str:
    """Normalise recognised CSV header spellings without inspecting filenames."""
    return name.strip().lower().replace("_", " ")


def read_efu(path: str | Path) -> list[Entry]:
    """Everything's EFU export. Malformed rows are skipped, not fatal."""
    return list(iter_efu(path))


def iter_efu(path: str | Path) -> Generator[Entry, None, None]:
    with open(path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is not None:
            reader.fieldnames = [_efu_field(name) for name in reader.fieldnames]
        for row in reader:
            filename = (row.get("filename") or "").strip()
            if not filename:
                continue
            try:
                size = int(row.get("size") or 0)
                if not 0 <= size <= (1 << 63) - 1:
                    size = 0  # SQLite file size is a nonnegative signed INTEGER
            except (TypeError, ValueError):
                size = 0
            mtime = 0.0
            raw_time = str(row.get("date modified") or "").strip()
            try:
                # Everything writes FILETIME ticks; other exports carry an ISO
                # string or an RFC-2822 date (e.g. "Mon, 12 Nov 2026 18:24:00 +0000").
                # parsedate_to_datetime was imported but never used, so RFC dates
                # silently became mtime=0.0 and the later index run re-read them.
                if re.fullmatch(r"\d{10,}", raw_time):
                    ticks = int(raw_time)
                    if ticks <= (1 << 64) - 1:
                        mtime = filetime_to_unix(ticks)
                elif raw_time:
                    import datetime
                    from email.utils import parsedate_to_datetime

                    try:
                        mtime = datetime.datetime.fromisoformat(
                            raw_time.replace("Z", "+00:00")
                        ).timestamp()
                    except ValueError:
                        mtime = parsedate_to_datetime(raw_time).timestamp()
            except (TypeError, ValueError, IndexError, OSError, OverflowError):
                mtime = 0.0
            yield Entry(path=filename, size=size, mtime=mtime)


def read_listary(path: str | Path) -> list[Entry]:
    """A Listary exported list: one absolute Windows path per line."""
    return list(iter_listary(path))


def iter_listary(path: str | Path) -> Generator[Entry, None, None]:
    with open(path, encoding="utf-8-sig", errors="replace") as handle:
        for line in handle:
            line = line.strip().strip('"')
            if not line or not PATH_RE.match(line):
                continue
            try:
                stat = Path(line).stat()
                yield Entry(path=line, size=stat.st_size, mtime=stat.st_mtime)
            except OSError:
                yield Entry(path=line, size=0, mtime=0.0)


def detect_format(path: str | Path) -> str:
    """'efu' when the file starts with an EFU header, else 'listary'."""
    with open(path, encoding="utf-8-sig", errors="replace") as handle:
        head = handle.readline(4096)
    try:
        fields = {_efu_field(name) for name in next(csv.reader([head]), [])}
    except csv.Error:
        return "listary"
    if "filename" in fields and ("date modified" in fields or "size" in fields):
        return "efu"
    return "listary"


def read_list(path: str | Path, fmt: str = "auto") -> list[Entry]:
    if fmt == "auto":
        fmt = detect_format(path)
    if fmt == "efu":
        return read_efu(path)
    return read_listary(path)


def iter_list(path: str | Path, fmt: str = "auto") -> Generator[Entry, None, None]:
    if fmt == "auto":
        fmt = detect_format(path)
    if fmt == "efu":
        yield from iter_efu(path)
    else:
        yield from iter_listary(path)


def seed_index(store, entries: Iterable[Entry]) -> dict:
    """Insert what the list knows into `files`; content extraction comes later.

    Rows already in the index keep their richer data — an upsert would only
    overwrite sha256/text with empties, so existing paths are counted as
    skipped instead.
    """
    added = 0
    skipped = 0
    for entry in entries:
        path = entry.path
        if store.get_file(path) is not None:
            skipped += 1
            continue
        store.upsert_file(
            path=path,
            size=entry.size,
            mtime=entry.mtime or 0.0,
            sha256="",  # no content yet: a later index run fills it
            kind=kind_for(path),
        )
        added += 1
    return {"added": added, "skipped": skipped}


# --------------------------------------------------------------------------
# Indexing rules from other tools.
#
# A file list seeds names; a tool's *configuration* is what actually makes the
# switch painless — it says which folders the person cares about and what to
# leave alone. Three readers, all best-effort: documented formats are parsed
# properly (Everything, Recoll); anything else goes through the generic
# reader, which lifts absolute paths out of INI/JSON text.


@dataclass(slots=True)
class ImportedRules:
    source: str
    roots: list[str]
    exclusions: list[str]
    # Saved queries are the real lock-in: retyping them is why people stay.
    queries: list[str] = field(default_factory=list)
    # Bookmarked/pinned files. They become AutoFind pins when the file is in
    # the index; paths pointing nowhere are ignored rather than invented.
    bookmarks: list[str] = field(default_factory=list)


def _clean_path(value: str) -> str:
    return value.strip().strip('"').rstrip("\\/") or ""


def _read_everything(path: Path) -> ImportedRules:
    roots: list[str] = []
    exclusions: list[str] = []
    fallback = ""
    with open(path, encoding="utf-8-sig", errors="replace") as handle:
        for line in handle:
            key, _, value = line.partition("=")
            key = key.strip().lower()
            if key not in ("folders", "exclusion_folders", "exclusions", "home_path"):
                continue
            parts = [p for p in (part.strip() for part in value.split(";")) if p]
            if key == "folders":
                roots.extend(p for p in parts if _clean_path(p))
            elif key in ("exclusion_folders", "exclusions"):
                exclusions.extend(p for p in parts if _clean_path(p))
            elif key == "home_path" and _clean_path(value):
                # A fallback: used only when the tool indexes nothing else,
                # so it never widens an explicit folder list.
                fallback = _clean_path(value)
    if not roots and fallback:
        roots.append(fallback)
    return ImportedRules("everything", roots, exclusions)


def _read_recoll(path: Path) -> ImportedRules:
    """`topdirs` are the roots; `skippedPaths`/`skippedNames` the exclusions.

    Recoll folds continuation lines that end in a backslash, and wraps
    skippedPaths in parentheses, so both shapes are normalised here.
    """
    text = path.read_text(encoding="utf-8", errors="replace").replace("\\\n", " ")
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        values[key.strip().lower()] = value.strip()
    roots = [
        part for part in (p.strip() for p in values.get("topdirs", "").split()) if part
    ]
    exclusions: list[str] = []
    for key in ("skippedpaths", "skippednames"):
        raw = values.get(key, "")
        raw = raw.replace("(", " ").replace(")", " ")
        exclusions.extend(part for part in (p.strip() for p in raw.split()) if part)
    return ImportedRules("recoll", roots, exclusions)


# Paths that are machine plumbing, not what a person wants re-indexed.
_CACHE_MARKERS = (
    "appdata", "library/caches", "/.cache", "node_modules", "__pycache__",
    "temp", "tmp", "recycle", "program files", "/windows/", "/system32/",
    "site-packages", "target/debug", "target/release", ".git",
)

_PATH_RE_ANY = re.compile(
    r"(?:[a-zA-Z]:\\[^\"',;{}\[\]\r\n]+|/[\w][^\"',;{}\[\]\r\n]*)"
)


def _read_generic(path: Path) -> ImportedRules:
    """Lift absolute paths out of any INI/JSON text (AnyTXT, TextSeek, ...).

    A path is a root unless it sits under a cache/system directory — an
    indexer's own cache is the most common value in these files and is never
    what the user meant by "index this".
    """
    raw = path.read_text(encoding="utf-8", errors="replace")
    # JSON writes backslashes doubled; undo that so C:////Docs becomes C://Docs.
    raw = raw.replace("\\\\", "\\")
    roots: list[str] = []
    seen: set[str] = set()
    for match in _PATH_RE_ANY.findall(raw):
        candidate = _clean_path(match)
        if len(candidate) < 4 or candidate.lower() in seen:
            continue
        probe = candidate.lower().replace("\\", "/")
        if any(marker in probe for marker in _CACHE_MARKERS):
            continue
        # Drop obvious file names: a root has no extension in its last part.
        tail = candidate.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
        if "." in tail and tail.rsplit(".", 1)[1].lower() in {
            "db", "json", "ini", "log", "dat", "exe", "dll", "txt", "cfg",
        }:
            continue
        seen.add(candidate.lower())
        roots.append(candidate)
    return ImportedRules("generic", roots, [])


def _read_json_roots(path: Path, source: str) -> ImportedRules:
    """Kensaku / Copernic / AnyTXT keep roots in JSON or INI text.

    Their formats are undocumented or differ by version, so the generic
    path-lifter does the work; the source label is kept for the report. A
    structured JSON `roots` array is read first when present, because it is
    unambiguous and avoids mistaking a UI setting for a folder.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        data = None
    roots: list[str] = []
    if isinstance(data, dict):
        raw = data.get("roots")
        if isinstance(raw, dict):
            roots = [str(key) for key in raw]
        elif isinstance(raw, list):
            roots = [str(item) for item in raw if isinstance(item, str)]
    if roots:
        return ImportedRules(source, [_clean_path(root) for root in roots], [])
    generic = _read_generic(path)
    generic.source = source
    return generic


def _read_anytxt(path: Path) -> ImportedRules:
    return _read_json_roots(path, "anytxt")


def _read_kensaku(path: Path) -> ImportedRules:
    return _read_json_roots(path, "kensaku")


def _read_copernic(path: Path) -> ImportedRules:
    return _read_json_roots(path, "copernic")


def _looks_like_path(value: str) -> bool:
    """A bookmark is a path, not a search phrase or a UI label."""
    text = value.strip().strip('"\'')
    if not text or len(text) > 600:
        return False
    return bool(
        re.match(r"^[A-Za-z]:[\\/]", text)
        or text.startswith(("/", "\\\\"))
        or (text.count("\\") + text.count("/")) >= 2
    )


def _add_bookmark(bookmarks: list[str], value: str) -> None:
    candidate = _clean_path(value)
    if candidate and _looks_like_path(candidate) and candidate not in bookmarks:
        bookmarks.append(candidate)


def _read_bookmark_attributes(raw: str) -> list[str]:
    """XML/INI attributes such as ``<favorite path="C:\\Users\\..." />``."""
    found: list[str] = []
    for match in re.findall(
        r"(?:bookmark|favorite|pinned)[^>\r\n]{0,80}?"
        r"(?:path|file|location|target)\s*=\s*[\"']([^\"']{1,600})[\"']",
        raw, re.IGNORECASE,
    ):
        _add_bookmark(found, match)
    return found


def _read_docfetcher(path: Path) -> ImportedRules:
    """DocFetcher properties: `root.folder`, exclusions and saved queries.

    The format is plain Java properties and varies by version, so only keys
    that say what they contain are trusted; everything else is ignored.
    """
    roots: list[str] = []
    exclusions: list[str] = []
    queries: list[str] = []
    bookmarks: list[str] = []
    raw = _read_text_bounded(path)
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith(("#", "!")):
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue
        name = key.strip().lower()
        text = value.strip().strip('"')
        if not text:
            continue
        if "bookmark" in name or "favorite" in name or "pin" in name:
            _add_bookmark(bookmarks, text)
        elif "exclu" in name or "ignore" in name:
            candidate = _clean_path(text)
            if candidate:
                exclusions.append(candidate)
        elif "root" in name or "folder" in name:
            candidate = _clean_path(text)
            if candidate:
                roots.append(candidate)
        elif "query" in name or "search" in name:
            if len(text) <= 200:
                queries.append(text)
    for candidate in _read_bookmark_attributes(raw):
        _add_bookmark(bookmarks, candidate)
    if not roots and _config_within_budget(path):
        roots = _read_generic(path).roots
    return ImportedRules("docfetcher", roots, exclusions, queries, bookmarks)


def _read_agent_ransack(path: Path) -> ImportedRules:
    """Agent Ransack exported searches: XML/INI text with `query=` fields."""
    raw = _read_text_bounded(path)
    queries = [
        match.strip()
        for match in re.findall(
            r"(?:query|searchfor)\s*[=:]\s*[\"']?([^\"'\r\n<>]{1,200})",
            raw,
            re.IGNORECASE,
        )
        if match.strip()
    ]
    bookmarks = _read_bookmark_attributes(raw)
    for line in raw.splitlines():
        key, sep, value = line.partition("=")
        if sep and any(word in key.lower() for word in ("bookmark", "favorite", "pin")):
            _add_bookmark(bookmarks, value)
    generic = _read_generic(path) if _config_within_budget(path) else ImportedRules("", [], [])
    return ImportedRules("agentransack", generic.roots, [], queries, bookmarks)


def import_queries(store, queries: list[str]) -> int:
    """Copy saved queries into the personal layer; duplicates stay distinct."""
    added = 0
    for query in queries:
        text = str(query).strip()
        if not text:
            continue
        store.save_search(text)
        added += 1
    if added:
        store.commit()
    return added


def import_bookmarks(store, paths: list[str]) -> int:
    """Pin bookmarked files that exist in this index; ignore the rest.

    A foreign bookmark is a path, not a promise that the file is indexed here.
    Pinning only known files keeps the personal layer honest and avoids
    creating a pin that points at nothing.
    """
    added = 0
    for raw in paths:
        row = store.get_file(str(raw).strip())
        if row is None or store.set_pin(int(row["id"]), True) is False:
            continue
        added += 1
    if added:
        store.commit()
    return added


_RULE_READERS = {
    "everything": _read_everything,
    "docfetcher": _read_docfetcher,
    "agentransack": _read_agent_ransack,
    "recoll": _read_recoll,
    "anytxt": _read_anytxt,
    "kensaku": _read_kensaku,
    "copernic": _read_copernic,
    "listary": _read_generic,
}

# Every source named in plan 2.1. `auto` is not a source, it is detection.
SOURCES = frozenset({
    "everything", "anytxt", "listary", "recoll", "kensaku", "copernic",
    "docfetcher", "agentransack",
})


def read_rules(source: str, path: str | Path) -> ImportedRules:
    """Read another tool's configuration as AutoFind indexing rules.

    `source="auto"` falls back to the generic reader for the tools that keep
    their format undocumented. A missing file raises FileNotFoundError so the
    caller can print a path the user can check.
    """
    cfg_path = Path(path)
    if not cfg_path.exists():
        raise FileNotFoundError(f"config not found: {cfg_path}")
    reader = _RULE_READERS.get(source)
    if reader is None:
        return _read_generic(cfg_path)
    return reader(cfg_path)


def apply_rules(home, rules: ImportedRules) -> dict:
    """Merge imported roots/exclusions into index-rules.json, additively.

    Existing entries are never dropped: a tool that knows about fewer folders
    than AutoFind already indexes must not shrink the index.
    """
    from .config import read_index_rules, save_index_rules

    current = read_index_rules(home)
    exclusions = list(current["exclusions"])
    known = {item.lower() for item in exclusions}
    for item in rules.exclusions:
        if item.lower() not in known:
            exclusions.append(item)
            known.add(item.lower())

    roots = dict(current["roots"])
    for root in rules.roots:
        if root not in roots:
            roots[root] = {"enabled": True}
    return save_index_rules(home, {"roots": roots, "exclusions": exclusions})
