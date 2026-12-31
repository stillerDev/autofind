"""Configuration and default locations.

The index lives in a single SQLite file inside the user profile, never in the
scanned tree: scanning a folder must not modify it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile

from .privacy import DEFAULT_CATEGORIES

APP_NAME = "autofind"
_LOGGER = logging.getLogger(__name__)

# Bounds shared by the index, the API and the extractors. Keeping them here
# makes a limit change a one-line edit instead of a hunt through seven modules.
MAX_FILE_BYTES = 20 * 1024 * 1024   # one cap for every extractor; bigger files are skipped
MAX_FILE_MB_CEILING = 1024          # a higher root override would hide real scans
MAX_PATH_CHARS = 1024              # longer paths break the rules file round-trip
MAX_TEXT_FIELD_CHARS = 200         # bounds snippets stored in logs and result rows

# Speed-first default. The hashing embedder needs neither a 96 MB model mmap
# nor a 17 MB tokenizer parse: a warm server stays around 65 MB RSS instead of
# 335 MB, and a one-shot CLI starts in ~280 ms instead of ~930 ms. The
# higher-quality static-e5 channel is still available with
# `AUTOFIND_EMBEDDER=auto` (server) or `--embedder auto` (CLI).
# This was a hidden `os.environ.setdefault` at import time: importing config
# mutated the whole process and made tests depend on import order. Keep the
# same default as an explicit constant instead.
DEFAULT_TEXT_EMBEDDER = "hashing"

EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "target",
        "dist",
        "build",
        ".idea",
        ".vscode",
        "$RECYCLE.BIN",
        "System Volume Information",
        "AppData",
        ".cache",
    }
)


def default_home() -> Path:
    override = os.environ.get("AUTOFIND_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".autofind"


# The first-run setup is a property of the installation, not of the webview's
# localStorage: clearing a cache must not replay the welcome screen on a machine
# that has been using the app for months, and a fresh profile must not skip it.
SETTINGS_FILE = "settings.json"


def read_settings(home: Path) -> dict:
    """Preferences written by `autofind config`, tolerant of a damaged file."""
    try:
        data = json.loads((Path(home) / SETTINGS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(home: Path, data: dict) -> None:
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    target = home / SETTINGS_FILE
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(target)


ONBOARDING_FILE = "onboarding.json"


def onboarding_done(home: Path) -> bool:
    """True once the welcome/setup screen has been completed or skipped."""
    try:
        data = json.loads((home / ONBOARDING_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(isinstance(data, dict) and data.get("done"))


def mark_onboarding_done(home: Path) -> bool:
    """Persist the completion flag; a native dismissal may still proceed."""
    temporary: Path | None = None
    try:
        home.mkdir(parents=True, exist_ok=True)
        target = home / ONBOARDING_FILE
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=home, prefix=target.name + ".",
            suffix=".part", delete=False,
        ) as staged:
            temporary = Path(staged.name)
            json.dump({"done": True}, staged, indent=2)
        temporary.replace(target)
        return True
    except OSError:
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def reset_onboarding(home: Path) -> bool:
    try:
        (home / ONBOARDING_FILE).unlink(missing_ok=True)
        return True
    except OSError:
        return False


@dataclass(slots=True)
class IndexConfig:
    """Tunables for scanning, chunking and storage."""

    home: Path = field(default_factory=default_home)
    chunk_chars: int = 1200
    chunk_overlap: int = 200
    max_file_bytes: int = MAX_FILE_BYTES
    # Files above this size contribute no full text: their name,
    # hash and visual vector still index. 0 disables the rule.
    content_skip_over_mb: int = 0
    min_file_bytes: int = 32
    batch_size: int = 32
    thumb_size: int = 320
    ocr_languages: str = "rus+eng"
    ocr_engine: str | None = None
    ocr_enabled: bool = True
    # Second OCR pass with a CJK-capable engine when the first one clearly could
    # not read the image. Costs a second pass only on screenshots that failed.
    ocr_cjk: bool = True
    ocr_cjk_model: str | None = None      # e.g. a japan/korean PP-OCR rec model
    ocr_cjk_keys: str | None = None       # its dictionary
    excluded_dirs: frozenset[str] = EXCLUDED_DIRS
    privacy: bool = True
    # Which groups of the privacy guard are on. `privacy` stays the master
    # switch (and the CLI's --no-privacy path); this is the finer choice the
    # panel exposes. Empty means "the filter is on but watches nothing".
    privacy_categories: frozenset[str] = DEFAULT_CATEGORIES
    allow_sensitive: bool = False
    watch_interval: float = 2.0
    watch_settle: float = 1.0
    # 0 = auto (min(4, cpu cores)); 1 = the old single-process pipeline.
    extract_workers: int = 0
    # "pack" (memory-mapped side file, default), "sqlite-vec" (vec0 tables,
    # needs the extension, ~7x slower per query here) or "blob" (the old
    # in-process numpy matrix, 2.6 s cold start).
    vector_backend: str = "pack"

    def __post_init__(self) -> None:
        # Settings written by `autofind config` must reach the running app.
        settings = read_settings(self.home)
        value = settings.get("content_skip_over_mb")
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_FILE_BYTES // (1024 * 1024):
            self.content_skip_over_mb = value
        # The built-in names are a default, not a life sentence: a project may
        # legitimately live in a `build` or `dist` directory. An explicit list
        # replaces the default (an empty list indexes everything).
        excluded = settings.get("excluded_dirs")
        if isinstance(excluded, list) and all(isinstance(name, str) for name in excluded):
            self.excluded_dirs = frozenset(
                name for name in excluded
                if name and "/" not in name and "\\" not in name
            )
        # Preferences are a file, not a dataclass argument: the panel edits
        # them while the server is running and the next launch must remember.
        prefs = read_privacy_prefs(self.home)
        if prefs is None:
            return
        if isinstance(prefs.get("enabled"), bool):
            self.privacy = prefs["enabled"]
        categories = prefs.get("categories")
        if isinstance(categories, list):
            # A typo used to be silently dropped, quietly disabling protection
            # for that category. Keep the historical behaviour (unknown names
            # are not protected) but make the mistake visible.
            unknown = [name for name in categories if name not in DEFAULT_CATEGORIES]
            if unknown:
                _LOGGER.warning(
                    "privacy.json: ignoring unknown categories: %s",
                    ", ".join(sorted(str(name) for name in unknown)),
                )
            self.privacy_categories = frozenset(
                name for name in categories if name in DEFAULT_CATEGORIES
            )

    @property
    def db_path(self) -> Path:
        return self.home / "index.db"

    @property
    def model_dir(self) -> Path:
        # The downloader already honoured this override; embedders used the
        # default home and silently missed models downloaded elsewhere.
        override = os.environ.get("AUTOFIND_MODELS_DIR")
        if override:
            return Path(override).expanduser()
        return self.home / "models"

    def ensure_home(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)


# The panel's privacy choices live in the config directory next to the index.
# They are deliberately not in the database: a rebuilt index should not reset
# the guard, and a backup of ~/.autofind should carry it.
PRIVACY_FILE = "privacy.json"


def read_privacy_prefs(home: Path) -> dict | None:
    try:
        data = json.loads((home / PRIVACY_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save_privacy_prefs(config: IndexConfig) -> None:
    try:
        config.home.mkdir(parents=True, exist_ok=True)
        (config.home / PRIVACY_FILE).write_text(
            json.dumps(
                {
                    "enabled": bool(config.privacy),
                    "categories": sorted(config.privacy_categories),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass


# Per-root indexing rules and global ignore patterns live next to the index,
# not in the scanned tree. They are user preferences (like privacy.json), so a
# rebuilt index does not reset them and a backup of the home carries them.
RULES_FILE = "index-rules.json"
MAX_RULE_PATTERNS = 200
MAX_PATTERN_CHARS = 256
MAX_RULE_ROOTS = 200

_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")


def normalise_patterns(values, *, field_name: str = "patterns") -> list[str]:
    """Validate UI-supplied ignore globs. Bad entries are rejected, not dropped.

    Patterns are glob fragments interpreted by `core.ignore`: `*.tmp`,
    `**/node_modules`, `.git`, or `/build` (anchored to the indexed root).
    Absolute drive/UNC paths, traversal segments and control characters would
    let a page aim a rule outside the indexed tree, so they are refused.
    """
    if not isinstance(values, list):
        raise ValueError(f"{field_name} must be a list")
    result: list[str] = []
    for raw in values:
        if not isinstance(raw, str):
            raise ValueError(f"{field_name} must contain only strings")
        pattern = raw.strip().replace("\\", "/")
        if not pattern:
            continue
        if len(pattern) > MAX_PATTERN_CHARS:
            raise ValueError(f"{field_name} entries are limited to {MAX_PATTERN_CHARS} characters")
        if any(char in pattern for char in ("\x00", "\r", "\n")):
            raise ValueError(f"{field_name} entries cannot contain control characters")
        if pattern.startswith("//") or _DRIVE_PREFIX.match(pattern):
            raise ValueError(f"{field_name} must be relative to the indexed root")
        if ".." in pattern.split("/"):
            raise ValueError(f"{field_name} cannot contain '..' traversal")
        if pattern not in result:
            result.append(pattern)
    if len(result) > MAX_RULE_PATTERNS:
        raise ValueError(f"at most {MAX_RULE_PATTERNS} {field_name} are allowed")
    return result


def normalise_dir_names(values, *, field_name: str = "excluded_dirs") -> list[str]:
    """Directory *names* for the scanner's exact-match `excluded_dirs` set."""
    names = normalise_patterns(values, field_name=field_name)
    for name in names:
        if "/" in name or "*" in name or "?" in name:
            raise ValueError(f"{field_name} must be plain directory names, not globs")
    return names


def empty_rules() -> dict:
    return {"roots": {}, "exclusions": []}


def read_index_rules(home: Path, *, strict: bool = False) -> dict:
    """Read index-rules.json, tolerating a missing or damaged file.

    Reads are defensive: a half-written file must never take the search UI
    down. Writes go through `save_index_rules`, which validates strictly.
    """
    try:
        data = json.loads((Path(home) / RULES_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return empty_rules()
    except (OSError, ValueError):
        if strict:
            raise
        return empty_rules()
    if strict:
        return _validate_index_rules(data)
    if not isinstance(data, dict):
        return empty_rules()
    roots: dict[str, dict] = {}
    raw_roots = data.get("roots")
    if isinstance(raw_roots, dict):
        for path, rule in list(raw_roots.items())[:MAX_RULE_ROOTS]:
            if not isinstance(path, str) or not isinstance(rule, dict):
                continue
            key = str(Path(path).expanduser())
            try:
                exclusions = normalise_patterns(
                    rule.get("exclusions") or [], field_name="root exclusions"
                )
                dirs = normalise_dir_names(rule.get("excluded_dirs") or [])
            except ValueError:
                continue
            roots[key] = {
                "enabled": rule.get("enabled") is not False,
                "exclusions": exclusions,
                "excluded_dirs": dirs,
                "max_file_mb": _safe_int(rule.get("max_file_mb"), 0, 0, MAX_FILE_MB_CEILING),
            }
    try:
        exclusions = normalise_patterns(data.get("exclusions") or [])
    except ValueError:
        exclusions = []
    return {"roots": roots, "exclusions": exclusions}


def rules_for_roots(home: Path, roots) -> dict[str, dict]:
    """Resolve index-rules.json for a concrete list of roots.

    Rules are keyed by the path as saved, which may be written with or without
    a trailing slash. Matching both the expanded and the resolved spelling
    keeps rules working when a drive letter changes case or a path is a symlink.
    Disabled roots are omitted; every other root carries the global exclusions
    plus its own, its extra directory names and its size cap.
    """
    stored = read_index_rules(home)
    global_exclusions = list(stored.get("exclusions") or [])
    saved_roots = stored["roots"]
    # Path equality uses the platform's case rules (Windows drive/folder
    # spellings are case-insensitive, POSIX is not). Normalising the lexical
    # path avoids touching unrelated saved drives just to compare their keys.
    by_path: dict[Path, dict] = {}
    for name, saved_rule in saved_roots.items():
        by_path.setdefault(Path(os.path.abspath(name)), saved_rule)
    result: dict[str, dict] = {}
    for raw in roots:
        path = Path(raw).expanduser()
        rule = saved_roots.get(str(path))
        if rule is None:
            rule = by_path.get(Path(os.path.abspath(path)))
        if rule is None:
            try:
                rule = by_path.get(path.resolve())
            except (OSError, RuntimeError):
                pass
        if rule is None:
            rule = {}
        if rule.get("enabled") is False:
            continue
        result[str(path)] = {
            "exclusions": global_exclusions + list(rule.get("exclusions") or []),
            "excluded_dirs": list(rule.get("excluded_dirs") or []),
            "max_file_mb": int(rule.get("max_file_mb") or 0),
        }
    return result


def eligible_roots(home: Path, roots) -> list[str]:
    """Root list with the entries disabled by index-rules.json removed."""
    return list(rules_for_roots(home, roots))


def _safe_int(value, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(value or default)))
    except (TypeError, ValueError):
        return default


def _validate_index_rules(payload) -> dict:
    """Validate the complete per-root and global rule catalog."""
    if not isinstance(payload, dict):
        raise ValueError("rules must be an object")
    raw_roots = payload.get("roots", {})
    if not isinstance(raw_roots, dict) or len(raw_roots) > MAX_RULE_ROOTS:
        raise ValueError(f"at most {MAX_RULE_ROOTS} roots are allowed")
    roots: dict[str, dict] = {}
    for raw_path, rule in raw_roots.items():
        if not isinstance(raw_path, str) or not isinstance(rule, dict):
            raise ValueError("each root must map to a rule object")
        if not raw_path.strip():
            raise ValueError("invalid root path")
        path = str(Path(raw_path.strip()).expanduser())
        if not path or len(path) > MAX_PATH_CHARS:
            raise ValueError("invalid root path")
        raw_mb = rule.get("max_file_mb", 0)
        if isinstance(raw_mb, bool) or not isinstance(raw_mb, (int, str)):
            raise ValueError(f"max_file_mb must be an integer between 0 and {MAX_FILE_MB_CEILING}")
        max_mb = _safe_int(raw_mb, 0, 0, MAX_FILE_MB_CEILING)
        try:
            parsed_mb = int(raw_mb)
        except (TypeError, ValueError):
            raise ValueError(f"max_file_mb must be an integer between 0 and {MAX_FILE_MB_CEILING}") from None
        if parsed_mb != max_mb:
            raise ValueError(f"max_file_mb must be an integer between 0 and {MAX_FILE_MB_CEILING}")
        roots[path] = {
            "enabled": bool(rule.get("enabled", True)),
            "exclusions": normalise_patterns(rule.get("exclusions") or [],
                                             field_name="root exclusions"),
            "excluded_dirs": normalise_dir_names(rule.get("excluded_dirs") or []),
            "max_file_mb": max_mb,
        }
    return {
        "roots": roots,
        "exclusions": normalise_patterns(payload.get("exclusions") or []),
    }


_RULES_WRITE_LOCK = threading.Lock()


def save_index_rules(home: Path, payload) -> dict:
    """Update named rule sections; omitted fields retain their saved values.

    A root-only save from either editor must not erase the global exclusions.
    Serialize read/merge/write within the process and publish one complete JSON
    file atomically, never a partial file from an interrupted write.
    """
    if not isinstance(payload, dict):
        raise ValueError("rules must be an object")
    home = Path(home)
    with _RULES_WRITE_LOCK:
        if "roots" not in payload or "exclusions" not in payload:
            data = _validate_index_rules({**read_index_rules(home, strict=True), **payload})
        else:
            data = _validate_index_rules(payload)
        home.mkdir(parents=True, exist_ok=True)
        target = home / RULES_FILE
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=home, prefix=target.name + ".",
                suffix=".part", delete=False,
            ) as staged:
                temporary = Path(staged.name)
                json.dump(data, staged, ensure_ascii=False, indent=2)
            temporary.replace(target)
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        return data


def portable_status(home: Path | None = None, executable: Path | None = None) -> dict:
    """Is the index home a `data` folder sitting next to the executable?

    A portable install carries its index with the app (`<exe dir>/data`), so
    the panel must not imply the data lives in the user profile. The answer is
    based on the *effective* home: an AUTOFIND_HOME override pointing anywhere
    else is not portable, even when an EXE happens to sit beside a data dir.
    """
    override = os.environ.get("AUTOFIND_HOME")
    effective = Path(home if home is not None else default_home()).expanduser().resolve()
    exe = Path(executable or sys.executable).expanduser().resolve()
    folder = exe.parent
    candidates = {folder.resolve(), (folder / "data").resolve(), (folder / "Data").resolve()}
    portable = bool(override) and effective in candidates
    return {
        "portable": portable,
        "home": str(effective),
        "executable": str(exe),
        "data_dir": str(folder / "data"),
        "env_override": bool(override),
    }
