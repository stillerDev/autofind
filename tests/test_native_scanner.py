"""Exact packed directory metadata, whole-directory fallback and policy parity."""

from __future__ import annotations

import os
import struct
import sys
from pathlib import Path

import pytest

from core import native_scanner, scanner
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import IndexCancelled, run_index
from core.store import Store

windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows find-data ABI")
record = struct.Struct("<QQIHH")


def fixture(root: Path, count=530):
    root.mkdir()
    for i in range(count):
        (root / f"clip{i:04d}.mp4").write_bytes(b"synthetic name-only")
    for name in (
        "R\u00e9sum\u00e9-\u6587-\U0001f600.txt",
        "secret.txt",
        "skip.txt",
        "ordinary.md",
        "unknown",
    ):
        (root / name).write_bytes(b"synthetic searchable content " * 4)
    (root / ".gitignore").write_text("skip.txt")
    nested = root / "subdirectory"
    nested.mkdir()
    (nested / "keep.txt").write_text("child document " * 4)


def signature(root, monkeypatch, mode, **kwargs):
    monkeypatch.setenv("AUTOFIND_NATIVE_SCANNER", mode)
    notices, errors = [], []
    rows = list(scanner.iter_entries([root], skipped=notices, scan_errors=errors, **kwargs))
    return [(e.path, e.kind, e.size, e.mtime.hex()) for e in rows], notices, errors


@windows
def test_find_data_exact_timestamp_order_and_unicode(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    stamps = [
        0,
        100,
        -100,
        123456700,
        -123456700,
        999999900,
        -999999900,
        1700000000123456700,
        1700000000123456800,
        4111012345678901000,
    ]
    for i, stamp in enumerate(stamps):
        path = root / f"{i:02d}-\u6587-\U0001f600.txt"
        path.write_text("synthetic" * (i + 1))
        os.utime(path, ns=(stamp, stamp))
    listing = native_scanner.list_directory(str(root))
    assert listing is not None, "native DLL not loaded or ordinary directory unsupported"
    with os.scandir(root) as cursor:
        expected = [
            (e.name, e.stat().st_file_attributes, e.stat().st_size, e.stat().st_mtime.hex())
            for e in cursor
        ]
    assert [(name, attrs, size, stamp.hex()) for name, attrs, size, stamp in listing] == expected


@windows
@pytest.mark.parametrize("compact", ["0", "1"])
def test_wide_scan_matches_late_manifests_privacy_nested_paths(tmp_path, monkeypatch, compact):
    root = tmp_path / "source"
    fixture(root)
    monkeypatch.setenv("AUTOFIND_COMPACT_SCAN_PATHS", compact)
    baseline = signature(root, monkeypatch, "0", defer_unknown=True)
    observed = []
    real = native_scanner.list_directory

    def track(path, checkpoint=None):
        result = real(path, checkpoint)
        observed.append((path, result is not None))
        return result

    monkeypatch.setattr(native_scanner, "list_directory", track)
    assert signature(root, monkeypatch, "1", defer_unknown=True) == baseline
    assert observed == [(str(root), True)]
    assert not any(row[0].endswith("skip.txt") for row in baseline[0])
    assert any("secret.txt" in item[0] for item in baseline[1])


@windows
def test_prefix_mismatch_falls_back_to_complete_original_cursor(tmp_path, monkeypatch):
    root = tmp_path / "source"
    fixture(root)
    baseline = signature(root, monkeypatch, "0")
    original = native_scanner.list_directory(str(root))
    assert original is not None
    # Valid shape but reordered first two names/rows is enough to reject
    # a second enumeration before any of its rows reach privacy or pruning.
    rows = list(original)
    first, second = rows[:2]
    rows[0], rows[1] = second, first
    names, packed = bytearray(), bytearray()
    for name, attrs, size, _mtime in rows:
        encoded = name.encode("utf-8")
        packed.extend(
            record.pack(size, native_scanner._EPOCH_TICKS, len(names), len(encoded), attrs)
        )
        names.extend(encoded)
    mismatch = native_scanner.NativeDirectory(bytes(packed), bytes(names))
    assert mismatch.valid()
    monkeypatch.setattr(native_scanner, "list_directory", lambda *_args: mismatch)
    assert signature(root, monkeypatch, "1") == baseline


def test_reject_malformed_packed_rows_before_publication():
    t = native_scanner._EPOCH_TICKS
    for data, names in (
        (b"x", b"a"),
        (record.pack(1, t, 1, 1, 0x20), b"aa"),
        (record.pack(1, t, 0, 2, 0x20), b"a"),
        (record.pack(1, t, 0, 1, 0x400), b"a"),
        (record.pack(1, t, 0, 1, 0x20), b"\xff"),
        (record.pack(1, t, 0, 1, 0x20), b"."),
        (record.pack(1, t, 0, 3, 0x20), b"a/b"),
        (record.pack(1, t, 0, 1, 0x20), b"ab"),
    ):
        assert not native_scanner.NativeDirectory(data, names).valid()


def test_native_late_error_and_cancel_close_handle(monkeypatch):
    class Fake:
        def __init__(self):
            self.advances = self.closed = 0

        def af_scan_open(self, _path):
            return 7

        def af_scan_advance(self, _state, count):
            assert count == 64
            self.advances += 1
            return -1 if self.advances > 1 else 0

        def af_scan_close(self, state):
            assert state == 7
            self.closed += 1

    fake = Fake()
    monkeypatch.setattr(native_scanner, "_load", lambda: fake)
    assert native_scanner.list_directory("synthetic") is None
    assert fake.advances == 2 and fake.closed == 1
    fake.advances = fake.closed = 0

    def interrupt():
        if fake.advances:
            raise IndexCancelled("synthetic cancellation")

    with pytest.raises(IndexCancelled):
        native_scanner.list_directory("synthetic", interrupt)
    assert fake.advances == 1 and fake.closed == 1


@windows
def test_any_reparse_point_falls_back_and_keeps_link_target_privacy(tmp_path, monkeypatch):
    root = tmp_path / "source"
    fixture(root)
    private = tmp_path / "secrets"
    private.mkdir()
    target = private / "example.txt"
    target.write_text("synthetic private-shaped content " * 3)
    try:
        (root / "ordinary_link.txt").symlink_to(target)
    except OSError:
        pytest.skip("creating symlinks unavailable")
    assert native_scanner.list_directory(str(root)) is None
    baseline = signature(root, monkeypatch, "0")
    assert signature(root, monkeypatch, "1") == baseline
    assert not any(row[0].endswith("ordinary_link.txt") for row in baseline[0])


@windows
def test_cancel_before_any_native_row_and_no_reindex_of_legacy_metadata(tmp_path, monkeypatch):
    root = tmp_path / "source"
    fixture(root)
    monkeypatch.setenv("AUTOFIND_NATIVE_SCANNER", "1")
    real = native_scanner.list_directory
    entered = False

    def wrapped(path, checkpoint):
        nonlocal entered
        entered = True
        return real(path, checkpoint)

    monkeypatch.setattr(native_scanner, "list_directory", wrapped)

    def poll():
        if entered:
            raise IndexCancelled("native enumeration stop")

    with pytest.raises(IndexCancelled):
        next(scanner.iter_entries([root], checkpoint=poll))
    cfg = IndexConfig(home=tmp_path / "home", ocr_enabled=False, extract_workers=1)
    cfg.ensure_home()
    embed = HashingEmbedder()
    with Store(cfg.db_path, embed.name, embed.dim) as store:
        monkeypatch.setenv("AUTOFIND_NATIVE_SCANNER", "0")
        first = run_index([root], cfg, store, embed, prune=True, workers=1)
        assert not first.failed and first.indexed
        ids = dict(store.conn.execute("SELECT path,id FROM files"))
        monkeypatch.setenv("AUTOFIND_NATIVE_SCANNER", "1")
        second = run_index([root], cfg, store, embed, prune=True, workers=1)
        assert not second.indexed and second.skipped == first.indexed
        assert second.pruned == second.failed == 0
        assert dict(store.conn.execute("SELECT path,id FROM files")) == ids
