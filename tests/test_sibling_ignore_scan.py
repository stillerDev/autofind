"""Sibling-bound rules must give exactly the canonical per-path verdict."""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from core.ignore import IgnoreSet, parse
from core.scanner import iter_entries


@pytest.mark.parametrize("insensitive", [False, True])
def test_sibling_verdict_parity(insensitive):
    ig = IgnoreSet(insensitive)
    rules = {
        "/": "*.top\ncache/",
        "C:/": "*.LOG\ncache/",
        "C:/Root": "drop/\n/alpha/*/file?.txt\n*.tmp\n!keep.tmp",
        "C:/Root/alpha": "DROP/\n!*.log\nsub/file*.TXT",
        "C:/Root/alpha/sub": "!file3.TXT\n*.toml",
        "C:/Root/drop": "!keep.tmp",
        "//Machine/Share": "logs/**/bad?.log\n*.tmp",
        "relative": "never/\n*.tmp",
    }
    for path, body in rules.items():
        ig.rules[ig._key(path)] = parse(body, insensitive)
    for parent in ("/", "C:/", "C:", "C:/Root", "C:/ROOT/Alpha", "C:/Root/alpha/sub",
                   "C:/Root/alpha/sub/third", "C:/Root/drop", "C:/Root/other/cache",
                   "//Machine/Share/logs", "//Machine/Share/logs/test",
                   "relative", "relative/never", "sibling"):
        match = ig.child_matcher(parent)
        for name in ("normal", "foo.tmp", "keep.tmp", "keep.log", "FILE2.TXT", "file3.TXT",
                     "note.toml", "drop", "cache", "bad2.log", "fake.top", "я.tmp"):
            for is_dir in (False, True):
                assert bool(match and match(name, is_dir)) == ig.is_ignored(
                    os.path.join(parent, name), is_dir
                ), (parent, name, is_dir)
        if os.name != "nt":
            for name in ("alpha\\sub\\file2.TXT", "\\", "drop\\keep.tmp"):
                assert bool(match and match(name, False)) == ig.is_ignored(os.path.join(parent, name), False)


def test_manifest_reload_and_overlapping_root_policies(tmp_path):
    a = tmp_path / "sub"
    a.mkdir()
    manifest = a / ".gitignore"
    extra = IgnoreSet()
    extra.rules[extra._key(str(tmp_path))] = parse("sub/omit.txt")
    for name in ("keep.txt", "foo.txt", "omit.txt"):
        (a / name).write_text("one synthetic searchable document" * 4)
    manifest.write_text("foo.txt")

    def get():
        return [Path(e.path).name for e in iter_entries([a, tmp_path], extra_ignore=extra)]
    assert get() == ["keep.txt"]
    original = Path.read_text

    def unavailable(self, *args, **kwargs):
        if self == manifest:
            raise OSError("manifest temporarily unavailable")
        return original(self, *args, **kwargs)

    with patch.object(Path, "read_text", unavailable):
        assert sorted(get()) == ["foo.txt", "keep.txt"]
    manifest.write_text("keep.txt")
    assert get() == ["foo.txt"]


def test_scanner_keeps_link_target_privacy_and_reports_broken_link(tmp_path):
    root = tmp_path / "view"
    root.mkdir()
    target = tmp_path / "secrets" / "real.txt"
    target.parent.mkdir()
    target.write_text("test data only " * 12)
    visible = root / "public.txt"
    visible.write_text("visible test data " * 8)
    (root / ".gitignore").write_text("*.tmp")
    try:
        (root / "alias.txt").symlink_to(target)
        (root / "broken.txt").symlink_to(tmp_path / "missing.txt")
    except OSError as exc:
        pytest.skip(f"creating symlinks unavailable on this filesystem: {exc}")
    skipped = []
    errors = []
    entries = list(iter_entries([root], skipped=skipped, scan_errors=errors))
    assert [Path(entry.path) for entry in entries] == [visible]
    assert skipped == [(str(target.resolve()), "directory 'secrets'")]
    assert any(Path(path).name == "broken.txt" for path, _reason in errors)
