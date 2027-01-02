# Explicit app-local SQLite stability experiment (Windows x64)

Python 3.13.13 on the test PC originally links SQLite 3.50.4
(source ID `2025-07-30 19:33:53 4d8adfb30e03f9cf27f800a2c1ba3c48fb4ca1b08b0f5ed59a4d5ecbf45e20a3`).
SQLite documents a very rare WAL-reset data corruption bug that affected
that release and was fixed in 3.51.3 or maintenance backports 3.50.7/3.44.6:
<https://www.sqlite.org/wal.html#the_wal_reset_bug>.
AutoFind uses WAL. This does not establish that any real AutoFind index
or installation was corrupted, and this experiment does not attempt to
reproduce corruption. SQLite 3.55.0 includes the upstream correction.

## Artifact provenance (public-domain SQLite)

- Published release: <https://sqlite.org/download.html>
- Binary: <https://sqlite.org/2026/sqlite-dll-win-x64-3550000.zip>
- Official ZIP SHA3-256: `5f7a30b2c16df8173222e9f2d32713ee894c0b8bc71e378d5880043ed3820a14`
- Actual ZIP size: 1,482,779 bytes. Verified the full SHA3-256 against the
  official download page **before** reading the DLL entry.
- Extracted only `sqlite3.dll`, 3,589,632 bytes; reproducible SHA256
  `1f6993a4eb45403b6bf7145a1f08193634aea21b69b84ee8ce5ce2861e7ac94d`.
- SQLite version 3.55.0; source ID
  `2026-12-07 14:18:39 c63252be05c68d554991a6c822b67595ea358916c16f2c27d1c611000e56a985`.
- Official source: <https://sqlite.org/2026/sqlite-src-3550000.zip>;
  SHA3-256 `1f452f4ec87773effe57e6cb21a437383b90837d4ad68873de3cecca3c193f0f`;
  license/dedication: <https://www.sqlite.org/copyright.html>.
  Source release is available upstream; this file is the official prebuilt
  DLL, not a local recompile or patched third-party Python binary.

`python tools/fetch_sqlite_runtime.py` explicitly verifies and recovers
the same binary. A normal app launch never downloads anything.

## Opt-in only

`AutoFind-RND-SQLite.cmd` starts the Windows x64 CPython 3.13 source
build with `AUTOFIND_LOCAL_SQLITE=1`, an independent
`.qa-rnd-sqlite-user-home` profile, and default local port 18992.
This is intentionally **not** the current live index. Keep this launcher
separate from ordinary launchers, and do not point concurrently running
versions at the same database. No migrations or changes to file/WAL format
are requested by the bootstrap.

The package hook runs **before** importing sqlite3, including in
`run.py`, `python -m core.cli` and spawned process workers, and:
- Refuses a frozen executable, unsupported architecture/runtime, or a
  process that already loaded a SQLite DLL or Python sqlite module.
- Verifies official binary size/hash and app-local path. Uses an absolute
  DLL load with safe Windows dependency-search flags, no PATH edit.
- Checks actual module handle/path via WinAPI, the DLL's own source ID,
  Python connection version/source ID, required compile options and
  functional FTS3/4/5, RTree and math probes.
- Retains the loaded DLL for the whole process. Any failure terminates
  normal app startup with a clear error; it never silently claims the
  correction was installed. Start a **fresh process** with the flag unset
  for the original Python SQLite.
- Leaves original Python executable, DLL, extension, environment and
  existing AutoFind profiles untouched. The default launcher never
  imports the loader.

The official binary's compile options are not identical to CPython's:
notably the trigger-depth ceiling is 100 (old 1000), the mmap ceiling is
larger, and the optional extension list differs. The application-specific
functional checks pass; FTS4 operates even though the official compile
options report FTS3 without a distinct FTS4 option. The app uses a 1 GiB
write mmap cap, below both runtime ceilings. No installer/PyInstaller
support, other Python versions, performance or general security guarantee
is claimed. This is a stability candidate, not an unconditional speed
or RAM optimization.

## Isolated compatibility evidence

`python tools/check_sqlite_runtime.py --http` creates a temporary 75-file corpus
and fresh profiles. It runs the application's actual background IndexJob,
using two real spawned extractors, on old and new runtimes. Separate
tasks submitted to the same worker-pool implementation verify two distinct
worker PIDs' **actual** DLL paths and versions. All 75 files indexed on
each arm, zero failed/restarts. Eight path-normalized SQL fingerprints
(file rows, packed text, chunks, both vectors, image payloads, symbols,
raw FTS5 bm25 scores) match; six hybrid queries match exactly, with
fixed older mtimes to make wall-clock recency rounding invariant. Both
real CLI launch routes (`run.py` and `-m core.cli`) match aside from
response timing. Direct `run.py index --workers 2` also matches the GUI
index fingerprints. The actual `run.py --no-browser` HTTP server in each
independent temporary profile returns identical search payload facts and
health reports 75 indexed files. Both runtimes export/restore their own
backup and restore the opposite runtime's archive into a third temporary
profile; all DB fingerprints and top-eight hits (six queries against the
same restored corpus) are exact. SQLite-vec v0.1.9
loaded and returned identical KNN scores. Ordinary two-writer/reader WAL
transaction test committed 40 rows/sum 380, then successful checkpoint
and integrity-check under both. All six startup regression cases passed
(default no import, actual path/version/PATH invariant, already-loaded,
missing, corrupt and unsupported-platform paths); 94 focused tests passed
with the patched runtime (including FTS updates, transfer, SQLite-vec,
generation clocks, checkpoints, prepared writes and integrity).
Ruff/mypy for the bootstrap are clean. This is not a full-suite result:
full default/opt-in integration checks remain the release gate.
No existing user database was read, written or inspected.
