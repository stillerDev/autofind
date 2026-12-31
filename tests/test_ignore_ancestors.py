"""Ignore rule lookup: applicable ancestor rules, never sibling prefixes."""
from __future__ import annotations

from pathlib import Path

from core.ignore import IgnoreSet, parse
from core.scanner import iter_entries


def _reference(ignore, path, is_dir):
    target = ignore._key(path)
    applicable = sorted(
        ((base, rules) for base, rules in ignore.rules.items()
         if base == target or target.startswith(base + "/")),
        key=lambda item: len(item[0]),
    )
    ignored = False
    for base, rules in applicable:
        relative = target[len(base):].lstrip("/")
        if not relative:
            continue
        parts = relative.split("/")
        for depth in range(1, len(parts)):
            if ignore._evaluate(rules, "/".join(parts[:depth]), True):
                return True
        verdict = ignore._evaluate(rules, relative, is_dir)
        if verdict is not None:
            ignored = verdict
    return ignored


def test_ancestor_lookup_matches_reference_with_nested_rules_and_siblings():
    for case_insensitive in (False, True):
        ignore = IgnoreSet(case_insensitive)
        for base, patterns in [
            ("C:/", "*.log\ncache/"), ("C:/root", "build/\n*.tmp\n!keep.tmp"),
            ("C:/root/a", "*.txt\n!keep.txt\nsub/blocked.*"),
            ("C:/root/ab", "*.png"), ("C:/root/a/sub", "!.hidden\n!blocked.txt"),
            ("/", "*.db"), ("/root", "!keep.db"), ("//server/share", "*.bak"),
            ("//server/share/sub", "!keep.bak"), ("relative", "*.txt"),
        ]:
            ignore.rules[ignore._key(base)] = parse(patterns, case_insensitive)
        for base in ("C:/root", "C:/root/a", "C:/root/a/sub", "C:/root/ab",
                     "C:/root/a/build", "C:/ROOT/A", "/root", "//server/share/sub",
                     "relative", "relative2", "C:/rootish"):
            for name in ("doc.txt", "keep.txt", "keep.tmp", "build", "cache", "foo.log",
                         "archive.db", "keep.db", "keep.bak", "other.bak", "blocked.txt",
                         ".hidden", "picture.png", "foo.tmp"):
                for is_dir in (False, True):
                    path = base + "/" + name
                    assert ignore.is_ignored(path, is_dir) == _reference(ignore, path, is_dir), path


def test_real_scan_does_not_apply_sibling_rules_or_reinclude_pruned_parent(tmp_path):
    (tmp_path / ".gitignore").write_text("*.tmp\n!keep.tmp\nbuild/\n!build/keep.txt\n")
    a = tmp_path / "a"
    ab = tmp_path / "ab"
    build = tmp_path / "build"
    for directory in (a, ab, build):
        directory.mkdir()
        for name in ("keep.txt", "normal.txt", "keep.tmp", "drop.tmp"):
            (directory / name).write_text("synthetic fixture " * 20)
    (a / ".gitignore").write_text("*.txt\n!keep.txt\n")
    actual = {str(Path(entry.path).relative_to(tmp_path)).replace("\\", "/")
              for entry in iter_entries([tmp_path], privacy=False)}
    assert actual == {"a/keep.txt", "a/keep.tmp", "ab/keep.txt", "ab/normal.txt", "ab/keep.tmp"}
