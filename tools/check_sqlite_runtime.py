"""Small app/CLI/WAL compatibility check on synthetic isolated profiles only."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import closing
from importlib import import_module
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def runtime_probe():
    # Explicitly activate before importing sqlite3; import sorting must not reorder.
    import_module("core")
    import sqlite3

    from core.sqlite_runtime import _module_path

    # Used as a real ProcessPoolExecutor task with the application's own
    # initializer, not a mock. Every worker reports its actual loaded DLL.
    time.sleep(0.15)
    return [os.getpid(), sqlite3.sqlite_version, str(_module_path()[1])]


def fixture(root):
    root.mkdir()
    for i in range(72):
        n = i + 2
        path = root / f"report{i:03}.txt"
        path.write_text(f"Document report {n} invoice customer synthetic alpha {n}. " * n, "utf-8")
    (root / "alpha.py").write_text(
        "def synthetic_ledger(amount):\n    return amount + 42\n" * 6, "utf-8"
    )
    (root / "unique.txt").write_text(
        "a unique reference qzmk5931 Russian document поиск файла invoice", "utf-8"
    )
    # Image/vector data exercise persisted image payloads; use no OCR for
    # this synthetic SQL compatibility run, not the normal app setting.
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (192, 128), (30, 43, 61))
    ImageDraw.Draw(image).rectangle((30, 45, 122, 96), fill=(200, 190, 80))
    image.save(root / "synthetic.png")
    # Fix old mtimes so the application's wall-clock recency bonus rounds
    # identically across launches; content/path equality remains exact.
    for i, path in enumerate(sorted(root.iterdir())):
        os.utime(path, (1262304000 + i, 1262304000 + i))


def facts(path):
    import sqlite3

    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("pragma integrity_check").fetchone() == ("ok",)
        queries = [
            "select path,size,mtime,sha256,kind,doc_date,text_hash from files order by path",
            "select hash,raw_len,block_size,offsets,data from file_texts order by hash",
            "select f.path,c.ord,c.start,c.len from chunks c join files f on f.id=c.file_id order by 1,2",
            "select f.path,v.dim,v.bits from file_vectors v join files f on f.id=v.file_id order by 1",
            "select path,sha256,width,height,thumb,ocr_text,ocr_engine,phash,ocr_boxes from images order by path",
            "select f.path,v.dim,v.vec from vectors v join images i on i.id=v.owner_id join files f on f.id=i.file_id order by 1",
            "select f.path,s.name,s.kind,s.line from symbols s join files f on f.id=s.file_id order by 1,2,3,4",
            "select f.path,c.ord,bm25(chunks_fts) from chunks_fts join chunks c on c.id=chunks_fts.rowid join files f on f.id=c.file_id where chunks_fts match 'invoice' order by 3,1,2",
        ]
        return [
            hashlib.sha256(repr(list(conn.execute(query))).encode()).hexdigest()
            for query in queries
        ]


def search_facts(path, *, limit=1):
    from core.embed import HashingEmbedder
    from core.search import hybrid_search
    from core.store import Store

    embedder = HashingEmbedder()
    with Store(path, embedder.name, embedder.dim, readonly=True) as db:
        return [
            [
                (hit.path, hit.kind, hit.score, hit.snippet, hit.channels)
                for hit in hybrid_search(db, embedder, q, limit=limit)
            ]
            for q in [
                "qzmk5931",
                "search",
                "synthetic_ledger",
                "ext:png",
                "поиск файла",
                "report073",
            ]
        ]


def extension_probe():
    import sqlite3

    try:
        import sqlite_vec
    except ImportError:
        return "not installed"
    with closing(sqlite3.connect(":memory:")) as conn, conn:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        conn.execute("CREATE VIRTUAL TABLE vv USING vec0(embedding float[2])")
        conn.execute("INSERT INTO vv(rowid,embedding) VALUES(1,'[1,2]'),(2,'[3,4]')")
        rows = conn.execute(
            "select rowid,distance from vv where embedding match '[1,2]' and k=2 order by distance"
        ).fetchall()
        assert rows[0] == (1, 0.0)
        return [conn.execute("select vec_version()").fetchone(), rows]


def concurrent_wal_probe(path):
    """Ordinary writer+reader coexistence; no corruption repro or injected fault."""
    import sqlite3

    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("pragma journal_mode=wal").fetchone() == ("wal",)
        conn.execute("CREATE TABLE ledger(id INTEGER PRIMARY KEY, amount INTEGER)")
    errors = []

    def writer(offset):
        try:
            with closing(sqlite3.connect(path, timeout=5)) as conn, conn:
                for n in range(20):
                    conn.execute("insert into ledger values(?,?)", (offset + n, n))
                    conn.commit()
        except Exception as exc:
            errors.append(str(exc))

    threads = [threading.Thread(target=writer, args=(base,)) for base in (1, 100)]
    for thread in threads:
        thread.start()
    with closing(sqlite3.connect(path, timeout=5)) as reader, reader:
        while any(thread.is_alive() for thread in threads):
            assert 0 <= reader.execute("select count(*) from ledger").fetchone()[0] <= 40
            time.sleep(0.005)
    for thread in threads:
        thread.join()
    assert not errors, errors
    with closing(sqlite3.connect(path)) as conn, conn:
        checkpoint = conn.execute("pragma wal_checkpoint(TRUNCATE)").fetchone()
        assert checkpoint == (0, 0, 0)
        assert conn.execute("pragma integrity_check").fetchone() == ("ok",)
        result = conn.execute("select count(*),sum(amount) from ledger").fetchone()
        assert result == (40, 380)
        return [result, checkpoint]


def _require_synthetic(home, base):
    base = base.resolve(strict=True)
    home = home.resolve()
    if (
        home.parent != base
        or not base.name.startswith("af-sqlite-compat-w127-")
        or not (base / ".synthetic-fixture").is_file()
        or home.exists()
    ):
        raise RuntimeError("benchmark refuses existing or non-synthetic profiles")


def arm(root, home):
    _require_synthetic(home, root.resolve().parent)
    if root.name != "corpus" or not root.is_dir():
        raise RuntimeError("invalid synthetic corpus")
    import_module("core")
    import sqlite3

    from core.api import IndexJob
    from core.config import IndexConfig
    from core.index_pool import _open_pool
    from core.sqlite_runtime import _module_path
    from core.transfer import export_index, import_index

    config = IndexConfig(home=home, extract_workers=2, ocr_enabled=False)
    with _open_pool(config, 2, embedder_preference="hashing") as pool:
        futures = [pool.submit(runtime_probe) for _ in range(4)]
        workers = [f.result(timeout=30) for f in futures]
    expected_version = sqlite3.sqlite_version
    expected_path = str(_module_path()[1])
    assert len({w[0] for w in workers}) >= 2
    assert all(w[1:] == [expected_version, expected_path] for w in workers)
    job = IndexJob(lambda: False)
    assert job.start([str(root)], config, config.db_path, False)
    job.thread.join(timeout=30)
    assert not job.thread.is_alive()
    snap = job.snapshot()
    assert not snap["error"], snap
    stats = snap["result"]
    assert stats["indexed"] == 75 and stats["failed"] == stats["worker_restarts"] == 0, snap
    fp = facts(config.db_path)
    searches = search_facts(config.db_path)
    wide_search = search_facts(config.db_path, limit=8)
    exported = home / "backup.zip"
    export_index(config.db_path, exported)
    restored = home / "restored"
    import_index(exported, restored)
    assert facts(restored / "index.db") == fp
    assert search_facts(restored / "index.db") == searches
    assert search_facts(restored / "index.db", limit=8) == wide_search
    with closing(sqlite3.connect(":memory:")) as db, db:
        source_id = db.execute("select sqlite_source_id()").fetchone()[0]
    print(
        json.dumps(
            {
                "version": expected_version,
                "source_id": source_id,
                "dll": expected_path,
                "workers": workers,
                "indexed": stats["indexed"],
                "fp": fp,
                "search": searches,
                "wide_search": wide_search,
                "extension": extension_probe(),
                "wal": concurrent_wal_probe(home / "wal_probe.db"),
            },
            ensure_ascii=True,
        )
    )


def cross_read(archive):
    _require_synthetic(Path(os.environ["AUTOFIND_HOME"]), archive.resolve().parent.parent)
    if archive.name != "backup.zip":
        raise RuntimeError("refusing non-fixture backup")
    import_module("core")

    from core.config import IndexConfig
    from core.transfer import import_index

    # Restore a backup written by the opposite runtime into an empty profile.
    config = IndexConfig()
    import_index(archive, config.home)
    path = config.db_path
    print(
        json.dumps(
            {
                "fp": facts(path),
                "search": search_facts(path),
                "wide_search": search_facts(path, limit=8),
            },
            ensure_ascii=True,
        )
    )


def http_smoke(home, env):
    """Start the user's run.py server route on an unshared temporary profile."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    port_file = home / "app.port"
    assert not port_file.exists(), "benchmark refuses a pre-existing server"
    logs = home / "http-smoke.log"
    with logs.open("wb") as log:
        proc = subprocess.Popen(
            [sys.executable, "run.py", "--no-browser", "--port", str(port)],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 15
            health = None
            while time.monotonic() < deadline and proc.poll() is None:
                # The profile-owned marker identifies our actual listener
                # even if the preferred port is taken by somebody else.
                if port_file.is_file():
                    bound = int(port_file.read_text("utf-8"))
                    base = f"http://127.0.0.1:{bound}"
                    try:
                        with urllib.request.urlopen(base + "/api/health", timeout=1) as response:
                            health = json.load(response)
                    except OSError:
                        pass
                    else:
                        break
                time.sleep(0.1)
            assert health and health["ok"] and health["files"] == 75
            with urllib.request.urlopen(
                base + "/api/search?q=qzmk5931&limit=1", timeout=5
            ) as response:
                payload = json.load(response)
            hits = payload["hits"]
            assert len(hits) == 1 and hits[0]["path"].endswith("unique.txt")
            keys = ("path", "name", "kind", "score", "snippet", "channels", "mtime", "size")
            # File numeric IDs/response timestamps can differ across
            # independent worker schedules; content and score cannot.
            return {k: hits[0][k] for k in keys if k in hits[0]}
        finally:
            # Only the child created above, never another AutoFind instance.
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)


def child_env(mode, home):
    env = os.environ.copy()
    env.update(
        AUTOFIND_LOCAL_SQLITE=mode,
        AUTOFIND_HOME=str(home),
        AUTOFIND_MODELS_DIR=str(home / "models"),
        AUTOFIND_EMBEDDER="hashing",
        AUTOFIND_NO_THREADS="1",
        PYTHONIOENCODING="utf-8",
    )
    return env


def run(cmd, env):
    result = subprocess.run(
        cmd, env=env, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60
    )
    if result.returncode:
        raise RuntimeError(f"{cmd[1:]} failed: {result.stdout}\n{result.stderr}")
    return result.stdout


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", nargs=2)
    parser.add_argument("--cross-read", type=Path)
    parser.add_argument("--http", action="store_true")
    args = parser.parse_args()
    if args.arm:
        arm(*map(Path, args.arm))
        return
    if args.cross_read:
        cross_read(args.cross_read)
        return
    with tempfile.TemporaryDirectory(prefix="af-sqlite-compat-w127-") as tmp:
        base = Path(tmp)
        (base / ".synthetic-fixture").write_text("temporary fixtures only", "ascii")
        root = base / "corpus"
        fixture(root)
        rows = []
        for mode in ("0", "1"):
            home = base / f"home{mode}"
            env = child_env(mode, home)
            row = json.loads(run([sys.executable, __file__, "--arm", str(root), str(home)], env))
            rows.append(row)
            cli_home = base / f"cli{mode}"
            cli_env = child_env(mode, cli_home)
            run(
                [
                    sys.executable,
                    "run.py",
                    "index",
                    str(root),
                    "--workers",
                    "2",
                    "--embedder",
                    "hashing",
                    "--no-ocr",
                    "--quiet",
                ],
                cli_env,
            )
            assert facts(cli_home / "index.db") == row["fp"]
            # Exercise the actual command launchers too, including the
            # server's -m core.cli route; --local prevents forwarding to UI.
            cli = []
            for prefix in (["run.py"], ["-m", "core.cli"]):
                result = json.loads(
                    run(
                        [
                            sys.executable,
                            *prefix,
                            "--db",
                            str(home / "index.db"),
                            "search",
                            "qzmk5931",
                            "--json",
                            "--local",
                            "--limit",
                            "1",
                        ],
                        env,
                    )
                )
                result.pop("ms", None)  # elapsed time is not a search fact
                cli.append(result)
            assert cli[0] == cli[1], cli
            row["cli"] = cli[0]
            if args.http:
                row["http"] = http_smoke(home, env)
            print(
                json.dumps(
                    {
                        "version": row["version"],
                        "runtime": row["dll"],
                        "source_id": row["source_id"],
                        "workers": row["workers"],
                        "indexed": row["indexed"],
                        "extension": row["extension"],
                        "wal": row["wal"],
                        "cli": cli[0],
                    },
                    ensure_ascii=True,
                ),
                flush=True,
            )
        for key in ("fp", "search", "extension", "wal", "indexed", "cli"):
            assert rows[0][key] == rows[1][key], (key, rows[0][key], rows[1][key])
        if args.http:
            assert rows[0]["http"] == rows[1]["http"]
            print("Actual isolated run.py HTTP search payloads match.")
        for mode, other in (("0", "1"), ("1", "0")):
            source = base / f"home{other}" / "backup.zip"
            result = json.loads(
                run(
                    [sys.executable, __file__, "--cross-read", str(source)],
                    child_env(mode, base / f"reader{mode}"),
                )
            )
            assert result["fp"] == rows[int(other)]["fp"]
            assert result["search"] == rows[int(other)]["search"]
            assert result["wide_search"] == rows[int(other)]["wide_search"]
        print(
            "Exact app content, query scores, both CLI launchers, backup/restore and cross-version read verified."
        )


if __name__ == "__main__":
    main()
