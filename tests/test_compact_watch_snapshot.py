import math
import os
import time
from unittest.mock import patch

from core.config import IndexConfig
from core.scanner import FileEntry
from core.watch import Watcher, _CompactSnapshot


def test_compact_snapshot_exact_order_value_range_and_canonical_keys():
    snap = _CompactSnapshot()
    name = "a " * 100 + "file.txt"
    equivalent = (name + "x")[:-1]
    assert equivalent == name and equivalent is not name
    stamp = (2**63 - 1, -0.0)
    snap[name] = stamp
    snap["second"] = (2**64, 3.5)
    nan_stamp = (1, float("nan"))
    snap["nan"] = nan_stamp
    assert snap.canonical_path(equivalent) is name
    assert list(snap) == [name, "second", "nan"]
    assert snap[name] == stamp and math.copysign(1, snap[name][1]) == -1
    assert snap["second"] == (2**64, 3.5)
    assert snap["nan"] is nan_stamp
    snap[equivalent] = (2, 4.0)
    snap["second"] = (7, 9.0)
    assert list(snap) == [name, "second", "nan"]
    assert snap[name] == (2, 4.0) and snap["second"] == (7, 9.0)
    assert snap.get("missing") is None


def test_real_watch_snapshot_reuses_paths_and_exact_diff(tmp_path, monkeypatch):
    root = tmp_path / "corpus"
    root.mkdir()
    config = IndexConfig(home=tmp_path / "home", privacy=False, min_file_bytes=0)
    first_file = root / "old.txt"
    first_file.write_text("old")
    same_file = root / "same.txt"
    same_file.write_text("unchanged")
    gone = root / "gone.txt"
    gone.write_text("gone")
    watcher = Watcher([root], config, config.db_path, settle=0)
    monkeypatch.setenv("AUTOFIND_COMPACT_WATCH_SNAPSHOT", "0")
    previous_legacy = watcher._snapshot()
    monkeypatch.setenv("AUTOFIND_COMPACT_WATCH_SNAPSHOT", "1")
    previous_compact = watcher._snapshot()
    assert dict(previous_compact) == previous_legacy
    first_file.write_text("changed and longer")
    gone.unlink()
    (root / "new.txt").write_text("new")
    monkeypatch.setenv("AUTOFIND_COMPACT_WATCH_SNAPSHOT", "0")
    current_legacy = watcher._snapshot(previous_legacy)
    monkeypatch.setenv("AUTOFIND_COMPACT_WATCH_SNAPSHOT", "1")
    current_compact = watcher._snapshot(previous_compact)
    assert list(current_compact.items()) == list(current_legacy.items())
    assert watcher._diff(previous_compact, current_compact) == watcher._diff(previous_legacy, current_legacy)
    assert current_compact.canonical_path(str(same_file)) is previous_compact.canonical_path(str(same_file))


def test_compact_snapshot_retains_unsettled_failed_root_and_truncated_stamps(tmp_path, monkeypatch):
    root = tmp_path / "watch"
    root.mkdir()
    failed = root / "failed"
    failed.mkdir()
    config = IndexConfig(home=tmp_path / "home", privacy=False, min_file_bytes=0)
    watcher = Watcher([root], config, config.db_path, settle=60)
    now = time.time()
    writing = str(root / "writing.txt")
    offline = str(failed / "offline.txt")
    truncated = root / "truncated.txt"
    truncated.write_bytes(b"")
    os.utime(truncated, (now, now))
    gone = str(root / "gone.txt")
    previous = {writing: (10, now - 100), offline: (20, now - 100), str(truncated): (300, now - 100), gone: (40, now - 100)}
    compact = _CompactSnapshot()
    for key, stamp in previous.items():
        compact[key] = stamp
    def scan(roots, cfg, blocked, errors, **_kwargs):
        errors.append((str(failed), "offline"))
        return roots, iter([FileEntry(writing, 50, now, "text")])
    with patch("core.watch.scan_entries", side_effect=scan):
        monkeypatch.setenv("AUTOFIND_COMPACT_WATCH_SNAPSHOT", "0")
        expected = watcher._snapshot(previous)
        monkeypatch.setenv("AUTOFIND_COMPACT_WATCH_SNAPSHOT", "1")
        actual = watcher._snapshot(compact)
    assert list(expected.items()) == list(actual.items())
    assert set(actual) == {writing, offline, str(truncated)}
    assert watcher._diff(compact, actual) == ([], [gone])
