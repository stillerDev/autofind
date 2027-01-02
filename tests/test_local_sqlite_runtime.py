"""Fresh-process proofs for the explicit app-local SQLite opt-in."""
from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SUPPORTED = (
    sys.platform == "win32" and sys.version_info[:2] == (3, 13)
    and platform.machine().lower() in ("amd64", "x86_64")
    and (ROOT / "native/sqlite-runtime/sqlite3.dll").is_file()
)


def _run(script, flag, home):
    env = os.environ.copy()
    env.update(AUTOFIND_LOCAL_SQLITE=str(flag), AUTOFIND_HOME=str(home),
               AUTOFIND_MODELS_DIR=str(home / "models"))
    return subprocess.run(
        [sys.executable, "-c", script], cwd=ROOT, env=env,
        capture_output=True, text=True, timeout=30
    )


def test_default_core_import_does_not_import_sqlite(tmp_path):
    result = _run("import sys,core; assert '_sqlite3' not in sys.modules", 0, tmp_path)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not SUPPORTED, reason="verified Windows x64 CPython 3.13 artifact unavailable")
def test_app_local_runtime_proves_actual_module_and_sql_identity(tmp_path):
    script = """
import os,sys
original_path = os.environ.get('PATH')
original_executable = sys.executable
import core, sqlite3, json
from core.sqlite_runtime import _module_path, _DLL_DIR
assert os.environ.get('PATH') == original_path
assert sys.executable == original_executable
assert _module_path()[1] == (_DLL_DIR / 'sqlite3.dll').resolve()
with sqlite3.connect(':memory:') as conn:
    print(json.dumps(conn.execute('select sqlite_version(),sqlite_source_id()').fetchone()))
"""
    result = _run(script, 1, tmp_path)
    assert result.returncode == 0, result.stderr
    version, source = json.loads(result.stdout)
    assert version == "3.55.0"
    assert source.endswith("c63252be05c68d554991a6c822b67595ea358916c16f2c27d1c611000e56a985")


@pytest.mark.skipif(not SUPPORTED, reason="verified Windows x64 CPython 3.13 artifact unavailable")
def test_opt_in_refuses_an_already_loaded_runtime(tmp_path):
    result = _run("import sqlite3; import core", 1, tmp_path)
    assert result.returncode != 0
    assert "SQLite is already loaded" in result.stderr
    assert "AUTOFIND_LOCAL_SQLITE=1 refused" in result.stderr
    assert not (tmp_path / "index.db").exists()


@pytest.mark.skipif(not SUPPORTED, reason="verified Windows x64 CPython 3.13 artifact unavailable")
@pytest.mark.parametrize("corrupt", [False, True])
def test_bad_or_missing_binary_refuses_before_import(tmp_path, corrupt):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    if corrupt:
        (runtime / "sqlite3.dll").write_bytes(b"not the verified SQLite binary")
    script = f"""
import core,sys
from pathlib import Path
from core import sqlite_runtime as runtime
runtime._DLL_DIR = Path({str(runtime)!r})
try:
    runtime.activate()
except RuntimeError as err:
    assert 'AUTOFIND_LOCAL_SQLITE=1 refused' in str(err)
    assert '_sqlite3' not in sys.modules
else:
    raise AssertionError('unsafe runtime accepted')
"""
    result = _run(script, 0, tmp_path)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "index.db").exists()

def test_platform_guard_never_imports_sqlite(tmp_path):
    script = """
import core, sys, platform
from core import sqlite_runtime
platform.machine = lambda: "arm64"
try:
    sqlite_runtime.activate()
except RuntimeError as err:
    assert "validated only for Windows x64 CPython 3.13" in str(err)
    assert "_sqlite3" not in sys.modules
else:
    raise AssertionError("unsupported platform accepted")
"""
    result = _run(script, 0, tmp_path)
    assert result.returncode == 0, result.stderr
