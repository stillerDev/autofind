"""Path-level privacy guard.

"Nothing leaves the machine" is a promise about the network, not about the
index. OCR turns a screenshot of a password manager into plain text inside an
unencrypted SQLite file, and a full-disk scan happily swallows key material,
bank statements and medical records. So sensitive locations are dropped before
any text is read, and the drop is counted and reported instead of being silent.

The patterns are grouped into categories a person can reason about and switch
off one by one ("I do want my SSH keys searchable, but not browser sessions").
With every category on, the guard behaves exactly like the old single filter.

This is a filter, not encryption: a file that does not match these patterns is
still stored in the clear. `docs/privacy.md` says so explicitly.
"""

from __future__ import annotations

import fnmatch
import gc
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True, slots=True)
class PrivacyCategory:
    """One switchable group of sensitive paths."""

    id: str
    dirs: frozenset[str] = frozenset()
    files: tuple[str, ...] = ()
    fragments: tuple[str, ...] = ()


# The groups the panel lists, in order. Every pattern that used to live in the
# flat SENSITIVE_* tuples is in exactly one of them; the unions below are
# derived, so the default behaviour cannot drift from the category view.
CATEGORIES: tuple[PrivacyCategory, ...] = (
    PrivacyCategory(
        id="keys",
        dirs=frozenset({".ssh", ".gnupg", ".aws", ".azure", ".kube", "private keys"}),
        files=("id_rsa*", "id_ed25519*", "id_ecdsa*", "*.pfx", "*.p12", "*.keystore"),
        fragments=("appdata/roaming/microsoft/crypto",),
    ),
    PrivacyCategory(
        id="passwords",
        dirs=frozenset(
            {
                ".password-store",
                "1password",
                "bitwarden",
                "keepass",
                "keepassxc",
                "keychain",
                "passwords",
                "credentials",
            }
        ),
        files=("*.kdbx", "*.kdb", "*.keychain", "*.keychain-db"),
        fragments=("/library/keychains",),
    ),
    PrivacyCategory(
        id="wallets",
        dirs=frozenset({"wallets", "electrum", "ledger"}),
        files=("wallet.dat",),
    ),
    PrivacyCategory(
        id="browser",
        fragments=(
            "appdata/local/google/chrome/user data",
            "appdata/roaming/mozilla/firefox/profiles",
            "appdata/local/microsoft/edge/user data",
            "appdata/local/bravesoftware/brave-browser/user data",
            "appdata/roaming/opera software",
            "appdata/local/opera software",
            "appdata/local/vivaldi/user data",
            "appdata/roaming/vivaldi/user data",
            "appdata/local/yandex/yandexbrowser/user data",
            "appdata/local/chromium/user data",
            "appdata/roaming/thunderbird/profiles",
            "/.config/google-chrome",
            "/.config/chromium",
            "/.config/bravesoftware",
            "/.config/vivaldi",
            "/.config/opera",
            "/.config/yandex-browser",
        ),
    ),
    PrivacyCategory(
        id="mail",
        # Mail stores are full-text private correspondence: a .pst holds every
        # message and attachment the account ever received.
        dirs=frozenset({"thunderbird"}),
        # One .eml/.msg is usually an attachment someone saved on purpose and
        # expects to find again; a mailbox is the archive formats below plus
        # the profile directories. Blocking single messages cost real search
        # for no privacy gain — the store they came from is still refused.
        files=("*.pst", "*.ost", "*.mbox"),
        fragments=(
            "appdata/roaming/thunderbird/profiles",
            "appdata/local/thunderbird/profiles",
            "/.thunderbird",
            # Windows Mail / Calendar keeps its store here.
            "appdata/local/comms/unistore",
        ),
    ),
    PrivacyCategory(
        id="clipboard",
        # Clipboard managers exist to keep what people copy — passwords and
        # card numbers included — and they keep it in plain SQLite.
        dirs=frozenset({"ditto", "clipclip", "clipboardfusion", "copyq", "arsclip"}),
        files=("ditto.db", "clipboard*.db", "*.clip"),
        fragments=(
            "appdata/roaming/ditto",
            "appdata/local/ditto",
            "appdata/roaming/copyq",
            "appdata/roaming/clipboardfusion",
        ),
    ),
    PrivacyCategory(
        id="databases",
        # SQL dumps and database backups are a full copy of a production table
        # in one file. `*.sql` alone is not listed: schema files live in every
        # repository and dropping them would gut code search.
        files=("*dump*.sql", "*.sql.gz", "*.dump", "*.bak"),
    ),
    PrivacyCategory(
        id="business",
        # 1C and Bitrix are the two systems a Russian office runs on, and both
        # keep their data in files whose extension says nothing to a generic
        # filter: *.1cd is the whole accounting base, *.dt its backup.
        dirs=frozenset({"1cv8", "1cv8.1", "bitrix"}),
        files=("*.1cd", "*.dt", "*.cf", "*.cfu"),
        fragments=("appdata/roaming/1c/1cv8", "bitrix/backup", "bitrix/managed_cache"),
    ),
    PrivacyCategory(id="finance", dirs=frozenset({"bank statements"})),
    PrivacyCategory(id="medical", dirs=frozenset({"medical records"})),
    PrivacyCategory(
        id="secrets",
        dirs=frozenset({"secrets"}),
        files=(
            "*password*",
            "*passwd*",
            "*secret*",
            "*credential*",
            "*recovery*code*",
            "*seed*phrase*",
            "*.env",
            # Tool credentials that live as one small file in $HOME.
            ".netrc",
            "_netrc",
            ".npmrc",
            ".pgpass",
            ".my.cnf",
            "*.ovpn",
            "*.rdp",
        ),
        fragments=(
            # Registry of every credential the user's apps hand to DPAPI.
            "appdata/roaming/microsoft/protect",
            # Registry logins for every image the user ever pulled.
            "/.docker/config.json",
            "appdata/roaming/.docker/config.json",
        ),
    ),
)

DEFAULT_CATEGORIES = frozenset(category.id for category in CATEGORIES)

# Flat unions, kept for callers that only need "is this name sensitive at all"
# and for `doctor` / API summaries.
SENSITIVE_DIRS = frozenset().union(*(category.dirs for category in CATEGORIES))
SENSITIVE_FILES = tuple(
    pattern for category in CATEGORIES for pattern in category.files
)
SENSITIVE_FRAGMENTS = tuple(
    fragment for category in CATEGORIES for fragment in category.fragments
)

# Broad name globs are skipped for source code: blender ships `secrets.py`, and
# indexing a standard-library module is not a privacy incident. Explicit
# extensions and path fragments above still apply to code.
CODE_SUFFIXES = frozenset(
    {
        ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt",
        ".c", ".h", ".cpp", ".hpp", ".cs", ".rb", ".php", ".sh", ".ps1", ".lua",
    }
)
BROAD_NAME_GLOBS = frozenset({"*password*", "*passwd*", "*secret*", "*credential*"})


def _normalise(path: str | Path) -> str:
    return str(path).replace("\\", "/").lower()


def _enabled(categories: frozenset[str] | set[str] | None) -> frozenset[str]:
    if categories is None:
        return DEFAULT_CATEGORIES
    return frozenset(categories)


def sensitive_dirs(categories: frozenset[str] | set[str] | None = None) -> frozenset[str]:
    """Directory names to prune for the categories that are switched on."""
    active = _enabled(categories)
    return frozenset().union(
        *(category.dirs for category in CATEGORIES if category.id in active)
    )


def _glob_predicate(pattern: str) -> Callable[[str], bool]:
    """A plain function for the glob shapes the shipped categories use.

    `fnmatch.fnmatch` runs a compiled regex for every pattern of every row;
    a 52k-file privacy scan paid that twice per endpoint. Every shipped
    pattern is an exact name, a prefix, a suffix or a substring, so a direct
    string test is exact. Anything with `?` or `[` falls back to fnmatch so a
    future pattern cannot silently change meaning.
    """
    if "?" in pattern or "[" in pattern:
        return lambda name: fnmatch.fnmatch(name, pattern)
    if pattern.count("*") > 1:
        # An interior wildcard ("*dump*.sql") is neither a prefix nor a
        # suffix; reading it as one silently matched nothing. Translate the
        # glob once at build time instead of compiling a regex per file.
        rx = re.compile(fnmatch.translate(pattern))
        return lambda name: rx.match(name) is not None
    if pattern.startswith("*") and pattern.endswith("*") and len(pattern) > 2:
        needle = pattern[1:-1]
        return lambda name: needle in name
    if pattern.startswith("*"):
        needle = pattern[1:]
        return lambda name: name.endswith(needle)
    if pattern.endswith("*"):
        needle = pattern[:-1]
        return lambda name: name.startswith(needle)
    return lambda name: name == pattern


@dataclass(frozen=True, slots=True)
class _MatchState:
    dirs: frozenset[str]
    files: tuple[tuple[Callable[[str], bool], str, bool], ...]
    fragments: tuple[str, ...]
    filename_gate: Callable[[str], bool]


def _filename_gate(patterns: tuple[str, ...]) -> Callable[[str], bool]:
    """Fast negative filter; every possible hit still uses the ordered glob rules."""
    exact = set()
    prefixes, suffixes, needles = [], [], []
    for pattern in patterns:
        if "?" in pattern or "[" in pattern:
            # Unknown glob shapes must never narrow the canonical matcher.
            return lambda _name: True
        stars = pattern.count("*")
        if not stars:
            exact.add(pattern)
        elif stars == 1 and pattern.startswith("*"):
            suffixes.append(pattern[1:])
        elif stars == 1 and pattern.endswith("*"):
            prefixes.append(pattern[:-1])
        else:
            # Every literal segment is necessary, even for an interior wildcard.
            needles.append(max(pattern.split("*"), key=len))
    starts, ends = tuple(prefixes), tuple(suffixes)
    inside = re.compile("|".join(map(re.escape, needles))).search if needles else None

    def possible(name: str) -> bool:
        return (name in exact or name.endswith(ends) or name.startswith(starts)
                or (inside is not None and inside(name) is not None))

    return possible


@lru_cache(maxsize=32)
def _build_match_state(categories: frozenset) -> _MatchState:
    """Compile the active categories once, not once per indexed file."""
    active = _enabled(categories)
    dirs = frozenset().union(*(c.dirs for c in CATEGORIES if c.id in active))
    files = tuple(
        (_glob_predicate(pattern), pattern, pattern in BROAD_NAME_GLOBS)
        for category in CATEGORIES if category.id in active
        for pattern in category.files
    )
    fragments = tuple(
        fragment for category in CATEGORIES if category.id in active
        for fragment in category.fragments
    )
    return _MatchState(dirs, files, fragments, _filename_gate(tuple(pattern for _, pattern, _ in files)))


def match_reason(
    path: str | Path, categories: frozenset[str] | set[str] | None = None
) -> str | None:
    """Return why a path is sensitive, or None when it is fine to index.

    `categories` selects which groups apply; None means all of them.
    """
    text = _normalise(path)
    parts = [part for part in text.split("/") if part]
    if not parts:
        return None
    # The config passes a frozenset; a plain set from a programmatic caller
    # cannot be a cache key, so normalise that (rarer) case once per call.
    active = (
        categories if isinstance(categories, frozenset)
        else DEFAULT_CATEGORIES if categories is None
        else frozenset(categories)
    )
    state = _build_match_state(active)

    for part in parts[:-1]:
        if part in state.dirs:
            return f"directory '{part}'"

    reason = _filename_reason(parts[-1], state)
    if reason is not None:
        return reason
    return next((f"path contains '{fragment}'" for fragment in state.fragments if fragment in text), None)


def child_privacy_matcher(
    directory: str, categories: frozenset[str] | set[str] | None = None,
) -> Callable[[str], str | None]:
    """Bind the canonical parent once, without caching filenames or scan state."""
    active = _enabled(categories)
    state = _build_match_state(active)
    # Joining an empty tail can omit the separator on a Windows UNC share root.
    prefix = _normalise(os.path.join(directory, "x")[:-1])
    if prefix and not prefix.endswith("/"):
        return lambda name: match_reason(os.path.join(directory, name), active)
    parent_reason = next((f"directory '{part}'" for part in prefix.split("/") if part in state.dirs), None)

    # A basename has no slash. A fragment with slashes must already occur in
    # the parent, or its last slash must align with the parent's final slash.
    # Preserve rule order: an earlier boundary match can beat a later parent match.
    possible = tuple(fragment for fragment in state.fragments if "/" not in fragment
                     or fragment in prefix or prefix.endswith(fragment[:fragment.rfind("/") + 1]))

    def reason(name: str) -> str | None:
        if not name or "/" in name or "\\" in name:
            # POSIX permits literal backslashes in filenames. The canonical
            # privacy policy treats them as separators on every platform.
            return match_reason(os.path.join(directory, name), active)
        if parent_reason is not None:
            return parent_reason
        name = name.lower()
        matched = _filename_reason(name, state)
        if matched is None and possible:
            text = prefix + name
            return next((f"path contains '{frag}'" for frag in possible if frag in text), None)
        return matched

    return reason


def _filename_reason(name: str, state: _MatchState) -> str | None:
    if not state.filename_gate(name):
        return None
    dot = name.rfind(".")
    code = dot > 0 and name[dot:] in CODE_SUFFIXES
    for predicate, pattern, broad in state.files:
        if not (broad and code) and predicate(name):
            return f"filename matches '{pattern}'"
    return None


def is_sensitive(path: str | Path, categories: frozenset[str] | set[str] | None = None) -> bool:
    return match_reason(path, categories) is not None


def describe() -> dict:
    """Machine readable summary for `doctor` and /api/status."""
    return {
        "sensitive_dirs": sorted(SENSITIVE_DIRS),
        "sensitive_files": list(SENSITIVE_FILES),
        "sensitive_fragments": list(SENSITIVE_FRAGMENTS),
        "categories": [
            {
                "id": category.id,
                "dirs": sorted(category.dirs),
                "files": list(category.files),
                "fragments": list(category.fragments),
            }
            for category in CATEGORIES
        ],
    }


def indexed_sensitive(
    store,
    limit: int | None = None,
    categories: frozenset[str] | set[str] | None = None,
) -> list[dict]:
    """Files already in the index that the filter would now refuse."""
    found: list[dict] = []
    # Stream the cursor: materialising 52k sqlite Rows before looking at the
    # first one cost ~90 ms on every /api/privacy and /api/audit request.
    for row in store.conn.execute("SELECT id, path FROM files ORDER BY path"):
        reason = match_reason(row["path"], categories)
        if reason:
            found.append({"file_id": int(row["id"]), "path": row["path"], "reason": reason})
            if limit is not None and len(found) >= limit:
                break
    return found


# Only known derived artifacts of this exact database, including old versions
# and interrupted writes. Never match a backup/archive or another database.
_PURGE_SIDECAR = re.compile(
    r"(?:\.nameidx(?:\.[0-9a-fA-F]+\.bin)?|"
    r"\.bm25seal(?:\.tmp\d+)?|\.bm25\.[^.]+\.(?:pos\.npy|tfs\.npy|meta\.npz)|"
    r"\.(?:v\d+\.)?vec(?:\.[^.]+\.tmp)?|\.v\d+\.hot(?:\.[^.]+\.tmp)?)$"
)


def _discard_purge_sidecars(db_path: Path) -> None:
    for path in db_path.parent.glob(db_path.name + "*"):
        if _PURGE_SIDECAR.fullmatch(path.name[len(db_path.name):]):
            # Errors are deliberate: a locked cache may still expose private
            # content. Never report a successful purge while it remains.
            path.unlink(missing_ok=True)


def purge_indexed(
    store, categories: frozenset[str] | set[str] | None = None,
) -> dict:
    """Remove sensitive rows and their derived artifacts, not original files.

    Callers must reserve exclusive index access and close other Stores. This
    is logical removal of live index artifacts, not forensic erasure of disk
    sectors, copies or backups.
    """
    from . import nameindex, packed_content, vectors
    from .store import (
        _BM25_LOCK,
        _FILEVEC_CACHE,
        _FILEVEC_LOCK,
        clear_bm25_cache,
        clear_text_caches,
    )

    with _BM25_LOCK, packed_content.LOCK:
        # Invalidate detached builders before we delete sidecars. No sensitive
        # row is removed until all derived files can actually be discarded.
        clear_bm25_cache()
        clear_text_caches()
        nameindex.NAME_CACHE.clear()
        if store._checkout is not None:
            vectors.PACKS.release(store.path, store._checkout)
            store._checkout = None
        vectors.PACKS.drop(store.path)
        with _FILEVEC_LOCK:
            _FILEVEC_CACHE.update(key=None, ids=None, bits=None)
        store._regex_texts.clear()
        store._regex_text_version = None
        store._regex_text_bytes = 0
        store._regex_text_complete = False
        gc.collect()  # release any retired mmap views before unlink on Windows
        _discard_purge_sidecars(store.path)
        # Checkpoint before deleting rows, so an already-pinned WAL snapshot
        # fails without mutating index metadata.
        if store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise OSError("index WAL is in use; close other readers before privacy purge")
        store.conn.execute("PRAGMA secure_delete=ON")
        store.conn.execute("BEGIN IMMEDIATE")
        try:
            found = indexed_sensitive(store, categories=categories)
            for item in found:
                store.drop_file(item["file_id"])
            if not store.sealed:
                # Drop deleted FTS postings, not merely tombstone them.
                store.conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('optimize')")
            store.commit()
        except BaseException:
            store.rollback()
            raise
        # SQLite's freelist/WAL may otherwise still contain old OCR/text/path
        # bytes. These operations remove live logical remnants; they are not a
        # guarantee of physical-media erasure.
        store.conn.execute("VACUUM")
        store.commit()
        if store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise OSError("private rows removed but WAL cleanup blocked; retry privacy purge")
        _discard_purge_sidecars(store.path)
    return {"removed": len(found), "files": [item["path"] for item in found]}
