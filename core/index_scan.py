"""Filesystem scan policy for a single index run."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

from .compact_paths import CompactPathSet
from .config import IndexConfig, rules_for_roots
from .ignore import IgnoreSet
from .ignore import parse as parse_ignore
from .scanner import FileEntry, SkippedPaths, iter_entries


def scan_entries(
    roots: Sequence[str | Path],
    config: IndexConfig,
    blocked: SkippedPaths,
    scan_errors: list[tuple[str, str]] | None = None,
    *, shared_seen: CompactPathSet | None = None,
    defer_unknown: bool = False,
    checkpoint: Callable[[], None] | None = None,
) -> tuple[list[str | Path], Iterator[FileEntry]]:
    """Apply root rules and return the filtered roots plus a lazy scan iterator."""
    rules = rules_for_roots(config.home, roots)
    valid_roots = [
        root for root in roots
        if str(Path(root).expanduser()) in rules
    ]

    def entries() -> Iterator[FileEntry]:
        for root in valid_roots:
            root_path = str(Path(root).expanduser())
            rule = rules[root_path]
            extra_ignore: IgnoreSet | None = None
            if rule["exclusions"]:
                extra_ignore = IgnoreSet()
                base = extra_ignore._key(root_path)
                extra_ignore.rules[base] = parse_ignore(
                    "\n".join(rule["exclusions"]), extra_ignore.case_insensitive
                )
            max_bytes = config.max_file_bytes
            if rule["max_file_mb"]:
                max_bytes = min(max_bytes, rule["max_file_mb"] * 1024 * 1024)
            excluded = config.excluded_dirs | frozenset(rule["excluded_dirs"])
            yield from iter_entries(
                [root],
                excluded_dirs=excluded,
                max_bytes=max_bytes,
                min_bytes=config.min_file_bytes,
                privacy=config.privacy and not config.allow_sensitive,
                skipped=blocked,
                categories=config.privacy_categories,
                extra_ignore=extra_ignore,
                scan_errors=scan_errors,
                # A single scan set has exactly the same membership as prune.
                # Multiple roots may overlap and apply different policies, so
                # retain their original per-root dedup sets independently.
                seen_paths=shared_seen if len(valid_roots) == 1 else None,
                defer_unknown=defer_unknown,
                checkpoint=checkpoint,
            )

    return valid_roots, entries()


def eligible_changed_paths(paths: Sequence[str], roots: Sequence[str], config: IndexConfig) -> list[str]:
    """Filter specific filesystem events without walking every watched root."""
    from .scanner import IGNORE_FILES, _passes_privacy, kind_for

    policies = rules_for_roots(config.home, roots)
    out: list[str] = []
    for path in paths:
        candidate = Path(path)
        for root, rule in policies.items():
            base = Path(root)
            try:
                relative = candidate.relative_to(base)
            except ValueError:
                continue
            excluded = config.excluded_dirs | frozenset(rule["excluded_dirs"])
            if any(part in excluded for part in relative.parts[:-1]) or candidate.name in IGNORE_FILES:
                break
            if not _passes_privacy(str(candidate.resolve()), config.privacy and not config.allow_sensitive, None, config.privacy_categories):
                break
            ignores = IgnoreSet()
            parent = base
            ignores.add_directory(parent)
            for part in relative.parts[:-1]:
                parent /= part
                if ignores.is_ignored(str(parent), True):
                    break
                ignores.add_directory(parent)
            if ignores.is_ignored(path, False):
                break
            if rule["exclusions"]:
                extra = IgnoreSet()
                extra.rules[extra._key(root)] = parse_ignore("\n".join(rule["exclusions"]), extra.case_insensitive)
                if extra.is_ignored(path, False):
                    break
            try:
                stat = candidate.stat()
                if not candidate.is_file():
                    break
            except OSError:
                break
            cap = config.max_file_bytes
            if rule["max_file_mb"]:
                cap = min(cap, rule["max_file_mb"] * 1024 * 1024)
            if kind_for(path) == "other" or config.min_file_bytes <= stat.st_size <= cap:
                out.append(path)
            break
    return out
