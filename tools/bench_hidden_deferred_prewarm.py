"""Actual existing native-shell hidden start, isolated rank-cache A/B."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.bench_idle_webview import devtools, free_port, measure, visible, wait_for  # noqa: E402


def ram_flags():
    flags = {}
    for line in (ROOT/"AutoFind-RND-RAM.cmd").read_text(encoding="utf-8-sig").splitlines():
        if line.startswith('set "AUTOFIND_') and "%~dp0" not in line:
            key, value = line[5:-1].split("=", 1)
            flags[key] = value
    return flags


def seed(home, n, content_count):
    from core import nameindex
    from core.embed import HashingEmbedder
    from core.store import Store, clear_bm25_cache
    home.mkdir()
    db = home/"index.db"
    e = HashingEmbedder()
    with Store(db, e.name, e.dim) as store:
        c = store.conn
        for i in range(24):
            c.execute("INSERT INTO dirs(path) VALUES (?)",
                      (f"C:/Synthetic/AutoFind/Research Archive/Projects/Department {i}",))
        dirs = [row[0] for row in c.execute("SELECT dir_id FROM dirs ORDER BY dir_id")]
        assert len(dirs) == 24
        words = ["report-invoice", "alpha-config", "backend-notes", "project-search"]
        c.executemany("INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at) "
                      "VALUES (?,?,?,?,?,X'','text',1)", (
                          (i, dirs[i%24], f"{words[i % 4]}-{i:06}.txt", 1024+i%42, 1700000000+i%13)
                          for i in range(1, n+1)))
        for i in range(1, content_count+1):
            t = f"Synthetic invoice alpha project config report science {i} " + ("notes " * (1+i%13))
            store.replace_chunks(i, t, [(0, len(t))], e.encode_passages([t]), fresh=True)
        store.set_meta("symbols_backfilled", "1")
        store.commit()
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=True) as reader:
        assert len(nameindex.load(reader)) == n
        deadline = time.monotonic()+35
        while reader.inram_bm25(wait=0) is None:
            if time.monotonic() > deadline:
                raise TimeoutError("fixture BM25 not ready")
            time.sleep(.025)
        from core.deferred_prewarm import prove_reopenable
        assert prove_reopenable(reader) is not None, "fixture lacks verified rank sidecars"
    clear_bm25_cache()
    nameindex.NAME_CACHE.clear()
    return db


def actual_samples(proc, home):
    data = []
    pid = int((home/"backend.pid").read_text().strip())
    assert pid in [p.pid for p in proc.children(recursive=True)], "backend not owned by test shell"
    backend = psutil.Process(pid)
    for _ in range(3):
        m = backend.memory_full_info()
        whole = measure(proc)
        data.append({"backend_ws": m.rss/2**20, "backend_uss": m.uss/2**20,
                     "tree_ws": whole["ws"], "tree_uss": whole["uss"],
                     "webviews": sum("webview" in item[0].lower() for item in whole["rows"])})
        time.sleep(.15)
    return {k: round(statistics.median(row[k] for row in data), 2) for k in data[0]}


def canonical(value):
    return {k:v for k,v in value.items() if k != "ms"}


def sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def arm(args, mode, label, seed_db, add_dir):
    home = seed_db.parent.parent/label
    home.mkdir()
    # Only the synthetic seed and its derived artifacts; not any user profile.
    for source in seed_db.parent.glob("index.db*"):
        if source.is_file() and not source.name.endswith(("-wal", "-shm")):
            shutil.copy2(source, home/source.name)
    (home/"window.txt").write_text("100 100 920 720 0 0 1", encoding="ascii")
    (home/"onboarding.json").write_text('{"done":true}', encoding="ascii")
    port, devport = free_port(), free_port()
    env = {k:v for k,v in os.environ.items() if not k.startswith("AUTOFIND_")}
    env.update(ram_flags())
    env.update(AUTOFIND_HOME=str(home), AUTOFIND_PORT=str(port), AUTOFIND_HIDDEN="1",
               AUTOFIND_NO_TRAY="1", AUTOFIND_NO_HOTKEY="1", AUTOFIND_SHELL_DEBUG="1",
               AUTOFIND_LAZY_WEBVIEW="1", AUTOFIND_DEFER_HIDDEN_PREWARM=mode,
               AUTOFIND_NAME_CACHE_IDLE_SECONDS="0", AUTOFIND_EMBEDDER="hashing",
               PYTHON=str(Path(sys.executable).with_name("pythonw.exe")),
               WEBVIEW2_USER_DATA_FOLDER=str(home/"wv"),
               WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=f"--remote-debugging-port={devport}")
    base = f"http://127.0.0.1:{port}"
    log = home/"shell.log"
    payloads = {}
    times = {}

    def call(path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = Request(base+path, data=data, headers=headers or {})
        with urlopen(req, timeout=30) as resp:
            return json.load(resp)

    def time_call(label, fn):
        start = time.monotonic()
        result = fn()
        times[label] = round((time.monotonic()-start)*1000, 2)
        return result

    def go_search(name, query):
        raw = time_call(name, lambda: call("/api/search?"+urlencode({"q": query, "limit": 20})))
        assert raw["hits"], query
        payloads[name] = canonical(raw)
        return raw

    with log.open("wb") as stream:
        handle = subprocess.Popen([str(args.shell)], cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
                                  stderr=stream, creationflags=subprocess.CREATE_NO_WINDOW)
        proc = psutil.Process(handle.pid)

        def ready():
            try:
                data = call("/api/ready")
                return data if data.get("ready") else None
            except (OSError, ValueError):
                return None

        def log_text():
            return log.read_text(encoding="utf-8", errors="replace")

        started = time.monotonic()
        try:
            info = wait_for(ready, timeout=25)
            times["ready"] = round((time.monotonic()-started)*1000,2)
            assert not visible(handle.pid)
            if mode == "1":
                assert info.get("rank_cache_warmup") == "deferred", info
                assert info["warm_ms"] is None
            # Give legacy speculative HTTP warmup and startup diagnostics time
            # to settle; do not make real search/metadata requests before measuring.
            time.sleep(args.idle_seconds)
            initial = actual_samples(proc, home)
            assert initial["webviews"] == 0, initial
            stages = {"ready": info.get("rank_cache_warmup", "legacy")}
            token = (home/"mcp_token").read_text(encoding="utf-8").strip()
            auth = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

            def mcp_search():
                # Listing tools and readiness do not activate the rankers.
                assert call("/mcp", {"jsonrpc":"2.0", "id":1, "method":"tools/list"}, auth)["result"]
                if mode == "1" and args.first == "mcp":
                    assert call("/api/ready")["rank_cache_warmup"] == "deferred"
                message = {"jsonrpc":"2.0", "id":2, "method":"tools/call",
                           "params":{"name":"search", "arguments":{"query":"invoice alpha", "page_size":8}}}
                for label in ("mcp_first", "mcp_repeat"):
                    response = time_call(label, lambda: call("/mcp", message, auth))
                    assert "result" in response and not response["result"].get("isError"), response
                    payloads[label] = response["result"]

            def show_search(query):
                start = time.monotonic()
                (home/"shell-show.flag").write_text("show", encoding="ascii")
                wait_for(lambda: visible(handle.pid), timeout=15)
                times["show"] = round((time.monotonic()-start)*1000,2)
                wait_for(lambda: "page-ready" in log_text(), timeout=20)
                with devtools(devport) as evaluate:
                    wait_for(lambda: evaluate("Boolean(document.getElementById('q'))"))
                    evaluate("if (!document.getElementById('setup-screen').hidden) { finishOnboarding(); hideScreens(); } true")
                    # Observe the actual application's fetch without changing
                    # the query algorithm or rendering.
                    evaluate("""window.__qaResults = [];
                        const qaFetch = window.fetch;
                        window.fetch = async function (...args) {
                            const result = await qaFetch.apply(this,args);
                            const u = typeof args[0] === 'string' ? args[0] : args[0].url;
                            if (u.includes('/api/search?')) result.clone().json().then(x=>window.__qaResults.push(x));
                            return result;
                        }; true""")
                    t0 = time.monotonic()
                    evaluate(f"document.getElementById('q').value='{query}';document.getElementById('q').dispatchEvent(new Event('input',{{bubbles:true}}));true")
                    result = wait_for(lambda: evaluate("window.__qaResults.length ? window.__qaResults[0] : null"))
                    assert result["hits"], result
                    expected = json.dumps(result["hits"][0]["name"], ensure_ascii=True)
                    wait_for(lambda: evaluate(
                        f"Array.from(document.querySelectorAll('#grid .card .name')).some(x=>x.textContent.includes({expected}))"
                    ))
                    times["gui_first"] = round((time.monotonic()-t0)*1000,2)
                    payloads["gui_search"] = canonical(result)
                stages["after_gui_rank"] = call("/api/ready").get("rank_cache_warmup", "legacy")

            if args.first == "index":
                # Ordinary local POST, isolated test root (no prune).
                started_index = call("/api/index", {"roots":[str(add_dir)],"prune":False}, {"Content-Type":"application/json"})
                assert started_index["started"]
                finished = wait_for(lambda: (x if not x["running"] else None) if (x:=call("/api/progress")) else None, timeout=25)
                assert not finished.get("error") and finished["result"]["indexed"] == 1, finished
                if mode == "1":
                    assert call("/api/ready")["rank_cache_warmup"] == "deferred"
                go_search("index_search", "afterindexuniquetoken")
                stages["after_index_query"] = call("/api/ready").get("rank_cache_warmup","legacy")
            elif args.first == "mcp":
                mcp_search()
                stages["after_mcp_rank"] = call("/api/ready").get("rank_cache_warmup","legacy")
            else:
                show_search("invoice alpha")
                mcp_search()

            # Backend-only memory before WebView is opened in MCP/index cases.
            rank_memory = actual_samples(proc, home)
            if args.first != "gui":
                show_search("invoice alpha")
            go_search("api_first", "invoice report")
            go_search("api_repeat", "invoice report")
            after = actual_samples(proc, home)
            return {"mode": mode, "first": args.first, "startup": initial, "rank": rank_memory,
                    "visible": after, "times_ms": times, "stages": stages,
                    "parity_sha": sha(payloads), "query_shas": {name:sha(v) for name,v in payloads.items()},
                    **({"index_detail": payloads["index_search"]} if args.first == "index" else {})}
        finally:
            # Owned subprocess tree only; never stop a user's running shell.
            try:
                owned = [proc, *proc.children(recursive=True)]
            except psutil.NoSuchProcess:
                owned = []
            if handle.poll() is None:
                try:
                    if visible(handle.pid):
                        with devtools(devport) as evaluate:
                            evaluate("window.ipc.postMessage('quit'); true")
                    else:
                        handle.terminate()
                    handle.wait(timeout=4)
                except Exception:
                    if handle.poll() is None:
                        handle.terminate()
                        handle.wait(timeout=4)
            for child in reversed(owned):
                try:
                    if child.is_running():
                        child.terminate()
                except psutil.Error:
                    pass
            psutil.wait_procs(owned, timeout=5)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--shell", type=Path, required=True)
    parser.add_argument("--modes", default="0110")
    parser.add_argument("--first", choices=["mcp","gui","index"], default="mcp")
    parser.add_argument("--count", type=int, default=100_000)
    parser.add_argument("--content", type=int, default=3000)
    parser.add_argument("--idle-seconds", type=float, default=4.0)
    args = parser.parse_args()
    args.shell = args.shell.resolve()
    with tempfile.TemporaryDirectory(prefix="af-hidden-warm-") as directory:
        root = Path(directory)
        os.environ.update(ram_flags())
        os.environ["AUTOFIND_HOME"] = str(root/"seed")
        os.environ["AUTOFIND_EMBEDDER"] = "hashing"
        db = seed(root/"seed", args.count, args.content)
        add = root/"additional"
        add.mkdir()
        added = add/"afterindexuniquetoken.txt"
        added.write_text("afterindexuniquetoken fresh file in synthetic index", encoding="utf-8")
        # Keep the existing recency formula bit-comparable across sequential arms.
        os.utime(added, (1700000000, 1700000000))
        rows = []
        for i, mode in enumerate(args.modes):
            assert mode in ("0","1")
            label = f"arm-{i}"
            try:
                row = arm(args, mode, label, db, add)
                print(json.dumps(row), flush=True)
                rows.append(row)
            finally:
                home = root/label
                assert home.resolve().parent == root.resolve()
                if home.exists():
                    shutil.rmtree(home)
        assert len({r["parity_sha"] for r in rows}) == 1, [r["query_shas"] for r in rows]


if __name__ == "__main__":
    main()
