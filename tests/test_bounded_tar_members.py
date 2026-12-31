"""Bounded TAR metadata loading preserves member order, limits and fallbacks."""
from __future__ import annotations

import io
import sys
import tarfile
from unittest import mock

import pytest

from core.extract import archive


def _entry(tar, name, data=b"body"):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


@pytest.mark.parametrize("compression", ["w", "w:gz", "w:bz2", "w:xz"])
def test_bounded_tar_exact_prefix_and_pax_paths(tmp_path, monkeypatch, compression):
    path = tmp_path / "synthetic.tar"
    name = "prefix/" * 24 + "\u043e\u0442\u0447\u0435\u0442.txt"
    with tarfile.open(path, compression, format=tarfile.PAX_FORMAT) as tar:
        folder = tarfile.TarInfo("folder")
        folder.type = tarfile.DIRTYPE
        tar.addfile(folder)
        _entry(tar, "one.txt", b"alpha")
        symlink = tarfile.TarInfo("link.txt")
        symlink.type = tarfile.SYMTYPE
        symlink.linkname = "one.txt"
        tar.addfile(symlink)
        _entry(tar, name, "\u0431\u0435\u0442\u0430".encode())
        _entry(tar, "skip.png", b"not textual")
        _entry(tar, "bad.txt", b"\0binary")
        _entry(tar, "last.md", b"omega")
        _entry(tar, "past-limit.txt", b"excluded")
        for i in range(500):
            _entry(tar, f"tail{i}.txt")
    monkeypatch.setattr(archive, "MAX_ENTRIES", 7)
    for budget in (0, 40, 100000):
        monkeypatch.setenv("AUTOFIND_BOUNDED_TAR_MEMBERS", "0")
        expected = archive.extract_tar(path, budget)
        monkeypatch.setenv("AUTOFIND_BOUNDED_TAR_MEMBERS", "1")
        assert archive.extract_tar(path, budget) == expected
        if budget == 100000:
            assert f"=== {name} ===\n\u0431\u0435\u0442\u0430" in expected
            assert "omega" in expected and "excluded" not in expected
    path.unlink()


@pytest.mark.skipif(sys.version_info < (3, 13), reason="public TAR stream option requires Python 3.13")
def test_streaming_reads_all_headers_without_member_cache(tmp_path, monkeypatch):
    path = tmp_path / "large.tar"
    with tarfile.open(path, "w") as tar:
        for i in range(500):
            _entry(tar, f"{i}.txt")
    original_open = tarfile.open
    captured = []

    def spy(*args, **kwargs):
        opened = original_open(*args, **kwargs)
        captured.append(opened)
        return opened

    monkeypatch.setenv("AUTOFIND_BOUNDED_TAR_MEMBERS", "1")
    monkeypatch.setattr(archive, "MAX_ENTRIES", 2)
    with (mock.patch("tarfile.open", side_effect=spy),
          mock.patch.object(tarfile.TarFile, "getmembers", side_effect=AssertionError("unbounded"))):
        output = archive.extract_tar(path)
    assert output == "=== 0.txt ===\nbody\n\n=== 1.txt ===\nbody"
    assert len(captured) == 1 and captured[0].stream and captured[0].members == []
    assert captured[0]._loaded  # tail metadata checked, not silently skipped
    assert captured[0].closed


def test_old_runtime_option_falls_back_to_established_reader(tmp_path, monkeypatch):
    path = tmp_path / "fallback.tar"
    with tarfile.open(path, "w") as tar:
        _entry(tar, "one.txt", b"works")
    original_open = tarfile.open

    def legacy(*args, **kwargs):
        if "stream" in kwargs:
            raise TypeError("synthetic older Python")
        return original_open(*args, **kwargs)

    monkeypatch.setenv("AUTOFIND_BOUNDED_TAR_MEMBERS", "1")
    with mock.patch("tarfile.open", side_effect=legacy) as spy:
        assert archive.extract_tar(path) == "=== one.txt ===\nworks"
    assert spy.call_count == (2 if sys.version_info >= (3, 13) else 1)


def test_late_truncated_member_same_outcome(tmp_path, monkeypatch):
    path = tmp_path / "truncated.tar"
    with tarfile.open(path, "w") as tar:
        _entry(tar, "one.txt", b"first")
        _entry(tar, "tail.txt", b"x" * 10000)
    # Discard data from the final declared member, after a usable first entry.
    with path.open("r+b") as handle:
        handle.truncate(2048)
    monkeypatch.setattr(archive, "MAX_ENTRIES", 1)
    outcomes = []
    for mode in ("0", "1"):
        monkeypatch.setenv("AUTOFIND_BOUNDED_TAR_MEMBERS", mode)
        try:
            outcomes.append(("ok", archive.extract_tar(path)))
        except (tarfile.TarError, OSError) as exc:
            outcomes.append((type(exc).__name__, str(exc)))
    assert outcomes[0] == outcomes[1]
