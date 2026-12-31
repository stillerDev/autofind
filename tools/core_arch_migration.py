"""Exercise the actual Ultra -> Core -> Ultra database compatibility path.

All data, keys and backups are generated in a disposable temporary directory.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile


def cli(repo, env, *args):
    process = subprocess.run([sys.executable, "run.py", *map(str, args)],
                             cwd=repo, env=dict(env, PYTHONPATH=str(repo)),
                             text=True, encoding="utf-8", capture_output=True, timeout=90)
    if process.returncode:
        raise RuntimeError(f"{repo.name} {args}: {process.stdout[-800:]} {process.stderr[-1200:]}")
    return process.stdout


def snapshot(profile):
    with contextlib.closing(sqlite3.connect(profile / "index.db")) as db:
        return {
            "version": db.execute("PRAGMA user_version").fetchone()[0],
            "check": db.execute("PRAGMA quick_check").fetchone()[0],
            "files": db.execute("select id, path, size from files order by id").fetchall(),
            "pins": db.execute("select * from pins order by file_id").fetchall(),
            "notes": db.execute("select * from notes order by file_id").fetchall(),
            "tags": db.execute("select * from tags order by file_id,tag").fetchall(),
        }


def assert_hit(repo, env, term, filename):
    # The CLI is exercised, not just direct database tables.
    response = cli(repo, env, "search", "--local", "--json", "--embedder", "hashing", term)
    assert filename in response, response
    return response


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--old", type=pathlib.Path, required=True)
    parser.add_argument("--new", type=pathlib.Path, required=True)
    parser.add_argument("--out", type=pathlib.Path, required=True)
    args = parser.parse_args()
    checks = []
    with tempfile.TemporaryDirectory(prefix="af-core-upgrade-") as directory:
        root = pathlib.Path(directory)
        corpus = root / "corpus"
        corpus.mkdir()
        profile = root / "profile"
        profile.mkdir()
        backup = root / "backup"
        backup.mkdir()
        keep = corpus / "keep-invoice.txt"
        changing = corpus / "changing-report.txt"
        keep.write_text("contract keep invoice durable record " * 24, encoding="utf-8")
        changing.write_text("originalunique old report " * 24, encoding="utf-8")
        old_env = dict(os.environ, AUTOFIND_HOME=str(profile), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
                       AUTOFIND_NATIVE_FUZZY="1", AUTOFIND_NATIVE_HASHING="1",
                       AUTOFIND_SCOPE_INDEX="1", AUTOFIND_GENERATION_CLOCK="0")
        new_env = dict(old_env, AUTOFIND_GENERATION_CLOCK="1", AUTOFIND_HEADER_SLICE="1",
                       AUTOFIND_WEIGHTED_BATCHES="1", AUTOFIND_CONTENT_RECALL="1", AUTOFIND_QUERY_PLAN="1")
        def index(repo, env, path):
            cli(repo, env, "index", "--no-ocr", "--workers", "1", "--embedder", "hashing", path)

        index(args.old, old_env, corpus)
        cli(args.old, old_env, "pin", keep)
        cli(args.old, old_env, "note", keep, "important synthetic note")
        cli(args.old, old_env, "tag", keep, "retained-tag")
        first = snapshot(profile)
        assert len(first["files"]) == 2 and first["check"] == "ok"
        checks.append("Ultra creates valid schema, pin, tag and note")
        assert_hit(args.new, new_env, "content:originalunique", changing.name)
        index(args.new, new_env, corpus)
        assert snapshot(profile) == first
        checks.append("Core attaches legacy index without changing IDs/schema")
        changing.write_text("replacementunique new content " * 40, encoding="utf-8")
        index(args.new, new_env, changing)
        assert_hit(args.new, new_env, "content:replacementunique", changing.name)
        assert_hit(args.old, old_env, "content:replacementunique", changing.name)
        assert changing.name not in cli(args.old, old_env, "search", "--local", "--json", "--embedder",
                                        "hashing", "content:originalunique")
        assert snapshot(profile)["notes"] == first["notes"]
        assert snapshot(profile)["pins"] == first["pins"]
        assert snapshot(profile)["tags"] == first["tags"]
        checks.append("Core updates content; Ultra reads current index and retained note")
        # A writer built before the optional clock must still fire installed triggers.
        keep.write_text("ultrawriterunique contract durable record " * 25, encoding="utf-8")
        index(args.old, old_env, keep)
        assert_hit(args.new, new_env, "content:ultrawriterunique", keep.name)
        checks.append("Ultra writer after Core upgrade remains visible to Core")
        cli(args.new, new_env, "backup", "--to", backup)
        archives = list(backup.glob("*.zip"))
        assert len(archives) == 1, archives
        restored = root / "restored"
        restored_env = dict(new_env, AUTOFIND_HOME=str(restored))
        cli(args.new, restored_env, "restore", "--from", archives[0], "--json")
        restored_snapshot = snapshot(restored)
        assert restored_snapshot == snapshot(profile)
        assert_hit(args.new, restored_env, "content:replacementunique", changing.name)
        checks.append("Core backup/restore preserves schema, IDs and indexed contents")
    args.out.write_text(json.dumps({"checks": checks, "passed": len(checks)}, indent=2), encoding="utf-8")
    print(json.dumps(checks, indent=2))


if __name__ == "__main__":
    main()
