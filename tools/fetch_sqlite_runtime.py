"""Explicit provenance check and recovery of the official SQLite DLL.

No downloads occur when AutoFind starts. Running this tool explicitly fetches
only the pinned official release, verifies ZIP and DLL SHA hashes, then writes
the exact project-local runtime binary. It never writes to the Python install.
"""
from __future__ import annotations

import hashlib
import io
import os
import tempfile
import urllib.request
import zipfile
from pathlib import Path

URL = "https://sqlite.org/2026/sqlite-dll-win-x64-3550000.zip"
ZIP_SHA3 = "5f7a30b2c16df8173222e9f2d32713ee894c0b8bc71e378d5880043ed3820a14"
DLL_SHA256 = "1f6993a4eb45403b6bf7145a1f08193634aea21b69b84ee8ce5ce2861e7ac94d"
ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT / "native/sqlite-runtime"


def main() -> None:
    with urllib.request.urlopen(URL, timeout=30) as response:
        if response.geturl() != URL:
            raise RuntimeError("SQLite download redirected away from the verified release URL")
        archive = response.read(3_000_001)
    if len(archive) > 3_000_000 or hashlib.sha3_256(archive).hexdigest() != ZIP_SHA3:
        raise RuntimeError("official ZIP checksum mismatch; nothing extracted")
    with zipfile.ZipFile(io.BytesIO(archive)) as source:
        entry = source.getinfo("sqlite3.dll")
        if entry.file_size != 3_589_632:
            raise RuntimeError("unexpected SQLite DLL size")
        data = source.read(entry)
    if hashlib.sha256(data).hexdigest() != DLL_SHA256:
        raise RuntimeError("SQLite DLL checksum mismatch")
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    if DIRECTORY.resolve() != DIRECTORY:
        raise RuntimeError("refusing a runtime directory outside the project")
    target = DIRECTORY / "sqlite3.dll"
    if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == DLL_SHA256:
        print("Verified official DLL already present.")
        return
    # Stage beside the final file and replace only after all checks succeed.
    # A running process will keep Windows's DLL file lock, so never overwrite
    # the runtime by force or modify a global Python installation.
    path = None
    try:
        with tempfile.NamedTemporaryFile(dir=DIRECTORY, suffix=".dll.tmp", delete=False) as staged:
            path = Path(staged.name)
            staged.write(data)
        os.replace(path, target)
    finally:
        if path is not None:
            path.unlink(missing_ok=True)
    print("Verified official SQLite 3.55.0 written to the project-local runtime directory.")


if __name__ == "__main__":
    main()
