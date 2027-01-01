"""Archive member extension fast path preserves platform pathlib semantics."""
from __future__ import annotations

import io
import random
import tarfile
import zipfile
from pathlib import Path
from unittest.mock import patch

from core.extract import archive


def _legacy(name: str) -> bool:
    return Path(name).suffix.lower() in archive.TEXTUAL


def test_normal_and_unusual_member_names_match_pathlib():
    atoms = ["foo", "bar.txt", ".txt", "...txt", "x.", "..", ".", "", "C:", "C:xx", "a:foo", "\\", "//", "foo.PY", "foo.TXT ", "foo.\x00", "\u4e2d\u6587.txt"]
    names = ["a.txt/", "a.txt/.", "a.txt/..", "//server/share.txt", "C:.txt", "a\\file.txt", "a/../file.py"]
    rng = random.Random(44)
    for i in range(5000):
        names.append(("/" if i % 2 else "").join(rng.choices(atoms, k=rng.randrange(1, 5))))
    for name in names:
        assert archive._textual(name) == _legacy(name), repr(name)


def test_full_zip_and_tar_extraction_match_legacy(tmp_path):
    names = ["a/b/hello.txt", "a/other.BIN", ".hidden.txt", "a/..txt", "a/file.py", "a\\file.txt", "C:root.txt", "a.txt/.", "//server/share.txt", "notes.\u4e2d\u6587", "\u4e2d\u6587.csv"]
    zpath = tmp_path / "sample.zip"
    tpath = tmp_path / "sample.tar"
    with zipfile.ZipFile(zpath, "w") as z, tarfile.open(tpath, "w") as t:
        for index, name in enumerate(names):
            value = f"Unique content {index} for archive".encode()
            z.writestr(name, value)
            member = tarfile.TarInfo(name)
            member.size = len(value)
            t.addfile(member, io.BytesIO(value))
    for path in (zpath, tpath):
        for cap in (0, 40, 1000000):
            with patch.object(archive, "_textual", _legacy):
                expected = archive.extract_archive(path, cap)
            assert archive.extract_archive(path, cap) == expected


def test_common_archive_names_skip_path_object_creation():
    with patch.object(archive, "Path", side_effect=AssertionError("unnecessary Path allocation")):
        assert archive._textual("folder/data.CSV")
        assert not archive._textual("folder/photo.bin")
        assert not archive._textual("plain")
