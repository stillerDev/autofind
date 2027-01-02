"""Filesystem scanner.

Walks the configured roots, classifies files by extension and computes a
sha256 only when size or mtime changed, so a repeated run over an unchanged
tree costs almost nothing.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeVar

from .compact_paths import CompactPathSet
from .config import MAX_FILE_BYTES
from .ignore import IGNORE_FILES, IgnoreSet
from .privacy import child_privacy_matcher, match_reason, sensitive_dirs

if TYPE_CHECKING:
    from .native_scanner import NativeRow

TEXT_EXT = {
    ".txt", ".md", ".markdown", ".rst", ".log", ".csv", ".tsv", ".json",
    ".jsonl", ".ndjson", ".jsonc",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".tex",
    ".xml", ".svg", ".plist", ".diff", ".patch", ".nfo", ".org", ".adoc",
    ".asciidoc", ".textile", ".rmd", ".ipynb", ".properties",
    # Config/manifest/build files that are text but used to land in "other".
    ".bat", ".cmd", ".sln", ".vcxproj", ".filters", ".props", ".targets",
    ".recipe", ".manifest", ".editorconfig", ".gitignore", ".gitattributes",
    ".dockerfile", ".nix", ".tfstate", ".lock", ".sum", ".mod",
    ".typed", ".tex-json", ".vdf", ".usdc", ".mtlx", ".osl", ".oso",
    ".dat", ".qss", ".tslint", ".prettierrc", ".babelrc", ".env",
    # Templates, schemas and dotfiles: all plain text despite the odd suffix.
    ".json5", ".cjs", ".cts", ".mts", ".hbs", ".ejs",
    ".jade", ".pug", ".haml", ".slim", ".erb", ".liquid", ".mustache",
    ".njk", ".twig", ".xsd", ".xsl", ".xslt", ".dtd", ".rdf", ".owl",
    ".n3", ".ttl", ".sparql", ".rq", ".avsc", ".avdl", ".thrift",
    ".capnp", ".tfvars", ".nomad", ".eslintrc", ".stylelintrc",
    ".flake8", ".pylintrc", ".coveragerc", ".dockerignore", ".npmignore",
    ".gitmodules", ".mailmap", ".bashrc", ".zshrc", ".profile", ".vimrc",
    ".inputrc", ".htaccess", ".srt", ".vtt", ".ass", ".ssa",
}
# Every table below is disjoint: an extension is listed by exactly one of them,
# because `KIND_BY_EXT` is built by unpacking them in order and a repeat would
# make the kind depend on that order rather than on the data.
CODE_EXT = {
    ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt",
    ".c", ".h", ".cpp", ".hpp", ".cs", ".rb", ".php", ".sh", ".bash", ".ps1",
    ".sql", ".html", ".css", ".scss", ".vue", ".svelte", ".lua", ".swift",
    ".pyi", ".pyx", ".pxd", ".cxx", ".cc", ".hh", ".hxx", ".m", ".mm",
    ".r", ".jl", ".dart", ".ex", ".exs", ".erl", ".hrl", ".clj", ".cljs",
    ".scala", ".groovy", ".pl", ".pm", ".zig", ".nim", ".v", ".sv", ".vhd",
    ".vhdl", ".asm", ".s", ".fs", ".fsx", ".vb", ".pas", ".lisp", ".el",
    ".scm", ".rkt", ".hs", ".ml", ".mli", ".elm", ".cr", ".d", ".sol", ".ino",
    ".gd", ".glsl", ".hlsl", ".frag", ".vert", ".comp", ".geom", ".tesc",
    ".tese", ".metal", ".wgsl", ".cu", ".cuh", ".cmake", ".mk", ".gradle",
    ".proto", ".graphql", ".tf", ".hcl", ".shader",
    ".f", ".f90", ".f95", ".for", ".inl", ".glslfx", ".hlsli", ".fx",
    ".usda", ".rpy", ".qml",
}
DOC_EXT = {".pdf", ".docx", ".pptx", ".xlsx", ".epub", ".odt", ".ods", ".odp", ".rtf",
           # AnyTXT parity (plan 1.3): ebook and Chinese-office formats.
           ".fb2", ".mobi", ".azw3", ".ofd", ".wps", ".et"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif"}
# Archives and mail are containers: the text lives in their entries, and the
# extractor labels each one so a result can say where inside the file it found
# the match. `.7z` needs py7zr and stays out; Outlook `.msg` is mail here and
# is read through the optional `extract-msg` package (see core/extract/msgoutlook).
ARCHIVE_EXT = {".zip", ".tar", ".tgz", ".tbz2", ".txz", ".gz", ".bz2", ".xz"}
# Columnar data: a reader, not a text file. `.pq` is the abbreviation Parquet
# tools use for the same format.
PARQUET_EXT = {".parquet", ".pq"}
EMAIL_EXT = {".eml", ".mbox", ".msg"}
# A PST is a MAPI database, not a single RFC-822 message: its own reader.
PST_EXT = {".pst"}
# Sound (and video) have no useful text body. They are the one family we do
# NOT sniff: an mp3/wav can contain ASCII metadata, but treating that as a
# document produces garbage results.
AUDIO_EXT = {
    ".mp3", ".wav", ".flac", ".ogg", ".oga", ".opus", ".m4a", ".aac",
    ".wma", ".aiff", ".aif", ".alac", ".mid", ".midi", ".amr", ".ape",
    ".mp2", ".mka", ".m4b", ".caf", ".au", ".snd", ".voc", ".8svx",
}
VIDEO_EXT = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v",
    ".mpg", ".mpeg", ".3gp", ".ts", ".m2ts", ".vob", ".ogv", ".mk3d",
}
MEDIA_EXT = AUDIO_EXT | VIDEO_EXT

KIND_BY_EXT = {
    **dict.fromkeys(TEXT_EXT, "text"),
    **dict.fromkeys(CODE_EXT, "code"),
    ".pdf": "pdf",
    ".docx": "docx",
    ".pptx": "pptx",
    ".xlsx": "xlsx",
    ".epub": "epub",
    # OpenDocument is one XML schema behind three extensions, so one kind.
    ".odt": "odt",
    ".ods": "odt",
    ".odp": "odt",
    ".rtf": "rtf",
    ".fb2": "fb2", ".mobi": "mobi", ".azw3": "mobi",
    ".ofd": "ofd", ".wps": "wps", ".et": "wps",
    **dict.fromkeys(IMAGE_EXT, "image"),
    **dict.fromkeys(ARCHIVE_EXT, "archive"),
    **dict.fromkeys(PARQUET_EXT, "parquet"),
    **dict.fromkeys(EMAIL_EXT, "email"),
    **dict.fromkeys(PST_EXT, "pst"),
}

SUPPORTED_KINDS = frozenset({
    "text", "code", "pdf", "docx", "pptx", "xlsx", "epub", "odt", "rtf",
    "image", "archive", "email", "other", "fb2", "mobi", "ofd", "wps", "pst",
    "parquet",
})


@dataclass(slots=True)
class FileEntry:
    path: str
    size: int
    mtime: float
    kind: str
    # Scanner metadata carries an optional advisory digest for changed files.
    indexed_digest: bytes | str | None = None


_BYTE_CONTROL_CHARS = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _sniff_head(head: bytes) -> bool:
    """Classify the same first 1024 decoded characters without redundant work."""
    if not head:
        return False
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return True
    if b"\x00" in head:
        return False
    from .extract.plain import _CONTROL_CHARS, BINARY_MARKERS, extract_plain_bytes

    if head.startswith(BINARY_MARKERS):
        return False
    sample_bytes = head[:1024]
    if sample_bytes.isascii():
        # Every decoder in the existing ladder is ASCII-compatible: UTF-16
        # BOMs were handled above, and a UTF-8 BOM cannot take this path.
        # If the first 1024 bytes
        # are ASCII, they are exactly the first 1024 decoded characters,
        # even when a later part of the 4 KiB probe contains Unicode.
        return len(_BYTE_CONTROL_CHARS.findall(sample_bytes)) / len(sample_bytes) < 0.04
    text = extract_plain_bytes(head)
    if not text:
        return False
    sample = text[:1024]
    return len(_CONTROL_CHARS.findall(sample)) / len(sample) < 0.04


def _is_probably_text(path: str | Path) -> bool:
    """Last-resort classification for unknown extensions and extensionless files.

    Reading 4 KiB is cheap compared with never indexing the contents. A NUL in
    the first block or a high control-character ratio means a real binary
    (dll/exe/pyc/media), which stays 'other' instead of filling the index with
    mojibake.
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    return _sniff_head(head)


# Only the indexing coordinator requests this advisory kind. It must resolve
# the actual text/other classification before submitting any extraction job.
DEFERRED_TEXT_OR_OTHER = "_deferred_text_or_other"


def _known_kind(path: str | Path) -> str | None:
    ext = os.path.splitext(os.fspath(path))[1].lower()
    # Known kinds come first: `.ts` is both TypeScript and an MPEG transport
    # stream, and the source-code meaning is the one the index has always used.
    known = KIND_BY_EXT.get(ext)
    if known is not None:
        return known
    if ext in MEDIA_EXT:
        return "other"  # audio/video: the one family we never text-sniff
    return None


def kind_for(path: str | Path) -> str:
    known = _known_kind(path)
    if known is not None:
        return known
    return "text" if _is_probably_text(path) else "other"


def sha256_file(path: str | Path, chunk: int = 1 << 20) -> bytes:
    if type(chunk) is int and chunk == 1 << 20:
        # Python 3.11+ hashes a blocking binary file with one reusable
        # readinto buffer. Avoid allocating a 1 MiB bytes object on every
        # iteration, especially for small Office files and screenshots.
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").digest()
    # Explicit non-default chunks retain the existing read(n) semantics.
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.digest()


def dedupe_roots(roots: Iterable[str | Path]) -> list[str]:
    """Normalise the root list: one string per real folder, no repeats.

    The list comes from the panel's textarea, so it can hold the same folder
    twice or a folder and its subfolder side by side; walking both walks the
    same files twice. Exact repeats are dropped (Windows paths are
    case-insensitive) and a root an earlier root already covers goes with
    them, so the first root decides what the scan covers.
    """
    resolved: list[str] = []
    for root in roots:
        text = str(root).strip()
        if not text:
            continue
        try:
            path = Path(text).expanduser()
            resolved.append(str(path.resolve()))
        except OSError:
            resolved.append(text)
    out: list[str] = []
    for root in resolved:
        key = os.path.normcase(root)
        if any(key == os.path.normcase(other) for other in out):
            continue
        if any(
            key.startswith(os.path.normcase(other).rstrip(os.sep) + os.sep)
            for other in out
        ):
            continue
        out.append(root)
    return out


class SkippedPaths(Protocol):
    """Append-only scan diagnostics; standalone callers can still use a list."""

    def append(self, item: tuple[str, str], /) -> None: ...


_Entry = TypeVar("_Entry")


def _polled_entries(entries: Iterable[_Entry], checkpoint: Callable[[], None]) -> Iterator[_Entry]:
    """Check once per group of raw entries, even if none will be indexed."""
    source = iter(entries)
    while True:
        checkpoint()
        batch = tuple(islice(source, 64))
        yield from batch
        if len(batch) < 64:
            return


def iter_entries(
    roots: Iterable[str | Path],
    excluded_dirs: frozenset[str] = frozenset(),
    max_bytes: int = MAX_FILE_BYTES,
    min_bytes: int = 32,
    privacy: bool = True,
    skipped: SkippedPaths | None = None,
    respect_ignore: bool = True,
    categories: frozenset[str] | set[str] | None = None,
    extra_ignore: IgnoreSet | None = None,
    scan_errors: list[tuple[str, str]] | None = None,
    seen_paths: set[str] | CompactPathSet | None = None,
    *, defer_unknown: bool = False, checkpoint: Callable[[], None] | None = None,
) -> Iterator[FileEntry]:
    """Yield supported files under every root, skipping noise directories.

    With `privacy` on, sensitive locations are dropped before they are opened and
    appended to `skipped` as (path, reason) so the caller can report the count.

    With `respect_ignore` on, `.gitignore` / `.cursorignore` / `.autofindignore`
    are honoured: an ignored directory is pruned from the walk (git semantics —
    nothing inside can be re-included) and ignored files never reach the index.

    The index coordinator may defer unknown extensions only inside size
    bounds: either possible result (text or other) is admitted. No standalone
    scanner/watcher caller opts in; changed files must be classified before
    extraction and out-of-bounds unknowns still need immediate sniffing.

    The walk uses `os.scandir` directly: on Windows the directory listing
    already carries size, mtime and file/dir type, so per-file `stat()`,
    `is_file()` and `Path.resolve()` round-trips disappear — the scan of a
    100k-file tree drops from ~20 s to ~4 s. Path resolution is cached per
    directory instead of per file, which keeps the same absolute paths for
    every regular file (only a symlinked *file* would previously have resolved
    to its target; those never matched a supported extension anyway).
    """
    seen: set[str] | CompactPathSet = seen_paths if seen_paths is not None else (
        CompactPathSet() if os.environ.get("AUTOFIND_COMPACT_SCAN_PATHS", "0") == "1" else set()
    )
    blocked = sensitive_dirs(categories) if privacy else frozenset()
    native_scan = None
    if os.name == "nt" and os.environ.get("AUTOFIND_NATIVE_SCANNER", "0") == "1":
        from .native_scanner import list_directory

        native_scan = list_directory
    for root in roots:
        if checkpoint is not None:
            checkpoint()
        base = Path(root).expanduser()
        try:
            base.stat()
        except OSError as exc:
            if scan_errors is not None:
                scan_errors.append((str(base), f"{type(exc).__name__}: {exc}"))
            continue
        if base.is_file():
            if not _passes_privacy(str(base.resolve()), privacy, skipped, categories):
                continue
            if extra_ignore is not None and extra_ignore.is_ignored(str(base), False):
                continue
            root_entry = _entry_for(base, max_bytes, min_bytes)
            if root_entry and root_entry.path not in seen:
                seen.add(root_entry.path)
                yield root_entry
            continue
        if not base.is_dir():
            continue
        ignore = IgnoreSet()
        stack = [str(base)]
        while stack:
            if checkpoint is not None:
                checkpoint()
            dirpath = stack.pop()
            native_listing = None
            try:
                with os.scandir(dirpath) as discovered:
                    raw = discovered if checkpoint is None else _polled_entries(discovered, checkpoint)
                    if native_scan is None:
                        listing = list(raw)
                    else:
                        # Keep the original cursor intact. Small directories
                        # need no extra Win32 enumeration at all. For a wide
                        # directory, retain only this bounded Python prefix;
                        # the packed reader must finish before we discard it.
                        listing = list(islice(raw, 512))
                        if len(listing) == 512:
                            native_listing = native_scan(dirpath, checkpoint)
                            if native_listing is not None and native_listing.matches_prefix(listing, checkpoint):
                                listing.clear()
                            else:
                                native_listing = None
                                listing.extend(raw)
            except OSError as exc:
                if scan_errors is not None:
                    scan_errors.append((dirpath, f"{type(exc).__name__}: {exc}"))
                continue
            # The directory listing already contains the ignore-manifest names.
            # Most folders contain none: avoid three negative filesystem probes
            # per directory. Windows case variants still take the normal loader.
            if respect_ignore:
                if native_listing is not None:
                    has_ignore = native_listing.has_manifest(IGNORE_FILES, checkpoint)
                else:
                    manifests = listing if checkpoint is None else _polled_entries(listing, checkpoint)
                    has_ignore = any(entry.name.lower() in IGNORE_FILES for entry in manifests)
                if has_ignore:
                    ignore.add_directory(dirpath)
            local_ignored = ignore.child_matcher(dirpath) if respect_ignore else None
            extra_ignored = extra_ignore.child_matcher(dirpath) if extra_ignore else None
            dir_resolved: str | None = None  # resolved once per directory
            child_privacy = None
            # Native rows are transient tuples; don't materialize an object
            # or a full path for every child in the directory.
            selected: Iterable[NativeRow | os.DirEntry[str]] = native_listing if native_listing is not None else listing
            prefix = os.path.join(dirpath, "x")[:-1] if native_listing is not None else ""
            for entry in selected if checkpoint is None else _polled_entries(selected, checkpoint):
                name = entry[0] if isinstance(entry, tuple) else entry.name
                # Dotfiles such as .env, .bashrc and .dockerignore are text and
                # indexed by design; only the ignore manifests themselves are
                # skipped here (their rules are applied by IgnoreSet above).
                if name in IGNORE_FILES:
                    continue
                is_dir = bool(entry[1] & 0x10) if isinstance(entry, tuple) else entry.is_dir(follow_symlinks=False)
                if is_dir:
                    # Windows junctions may report as directories while
                    # redirecting back up the tree or to sensitive locations.
                    if not isinstance(entry, tuple) and getattr(entry, "is_junction", lambda: False)():
                        continue
                    if name in excluded_dirs:
                        continue
                    subdir = prefix + name if isinstance(entry, tuple) else entry.path
                    if extra_ignored is not None and extra_ignored(name, True):
                        continue
                    if privacy and name.lower() in blocked:
                        if skipped is not None:
                            skipped.append((subdir, f"directory '{name.lower()}'"))
                        continue
                    if local_ignored is not None and local_ignored(name, True):
                        continue
                    stack.append(subdir)
                    continue
                path = prefix + name if isinstance(entry, tuple) else entry.path
                if local_ignored is not None and local_ignored(name, False):
                    continue
                if extra_ignored is not None and extra_ignored(name, False):
                    continue
                # Same classification as the single-file path: an unknown
                # extension is sniffed here too, instead of being labelled
                # "other" by the walk and "text" when passed in directly.
                if isinstance(entry, tuple):
                    size, mtime = entry[2], entry[3]
                else:
                    try:
                        stat = entry.stat()
                        if not entry.is_file():
                            continue
                        size, mtime = stat.st_size, stat.st_mtime
                    except OSError as exc:
                        if scan_errors is not None:
                            scan_errors.append((path, f"{type(exc).__name__}: {exc}"))
                        continue
                if dir_resolved is None:
                    dir_resolved = str(Path(dirpath).resolve())
                    if privacy:
                        child_privacy = child_privacy_matcher(dir_resolved, categories)
                full = path if dir_resolved == dirpath else os.path.join(dir_resolved, name)
                compact_prefix = (full[:-len(name)] if isinstance(seen, CompactPathSet)
                                  and name and "/" not in name and "\\" not in name else None)
                if compact_prefix is not None and isinstance(seen, CompactPathSet):
                    if seen.contains_parts(full, compact_prefix, name):
                        continue
                elif full in seen:
                    continue
                if child_privacy is not None:
                    reason = child_privacy(name)
                    if reason is not None:
                        if skipped is not None:
                            skipped.append((full, reason))
                        continue
                if (not isinstance(entry, tuple) and entry.is_symlink()
                        and not _passes_privacy(str(Path(full).resolve()), privacy, skipped, categories)):
                    continue
                if defer_unknown and min_bytes <= size <= max_bytes:
                    kind = _known_kind(path) or DEFERRED_TEXT_OR_OTHER
                else:
                    kind = kind_for(path)
                if kind != "other" and (size < min_bytes or size > max_bytes):
                    continue
                if compact_prefix is not None and isinstance(seen, CompactPathSet):
                    seen.add_parts(full, compact_prefix, name)
                else:
                    seen.add(full)
                yield FileEntry(full, size, mtime, kind)


def _passes_privacy(
    path: str,
    privacy: bool,
    skipped: SkippedPaths | None,
    categories: frozenset[str] | set[str] | None = None,
) -> bool:
    if not privacy:
        return True
    reason = match_reason(path, categories)
    if reason is None:
        return True
    if skipped is not None:
        skipped.append((path, reason))
    return False


def _entry_for(path: Path, max_bytes: int, min_bytes: int) -> FileEntry | None:
    kind = kind_for(path)
    if kind not in SUPPORTED_KINDS:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    if kind != "other" and (stat.st_size < min_bytes or stat.st_size > max_bytes):
        return None
    return FileEntry(str(path.resolve()), stat.st_size, stat.st_mtime, kind)
