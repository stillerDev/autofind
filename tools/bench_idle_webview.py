"""Synthetic visible -> tray -> visible cycles; no real user profile/actions."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from urllib.request import urlopen

import psutil
import websocket

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def wait_for(predicate, timeout=15):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        result = predicate()
        if result:
            return result
        time.sleep(.035)
    raise RuntimeError(f"Timed out: {predicate}")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def measure(process):
    rows = []
    for proc in [process, *process.children(recursive=True)]:
        try:
            m = proc.memory_full_info()
            rows.append((proc.name(), m.rss/2**20, m.uss/2**20))
        except psutil.Error:
            pass
    return {"ws": round(sum(row[1] for row in rows), 2),
            "uss": round(sum(row[2] for row in rows), 2), "rows": rows}


def samples(process, count=3):
    values = []
    for _ in range(count):
        values.append(measure(process))
        time.sleep(.4)
    return {key: round(statistics.median(x[key] for x in values), 2) for key in ("ws", "uss")}


def visible(pid, title="AutoFind"):
    user = ctypes.windll.user32
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    result = []
    def visit(hwnd, _):
        p = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and user.IsWindowVisible(hwnd):
            t = ctypes.create_unicode_buffer(256)
            user.GetWindowTextW(hwnd, t, len(t))
            if t.value == title:
                result.append(hwnd)
        return True
    user.EnumWindows(callback(visit), 0)
    return bool(result)


def seed(db):
    from core import nameindex
    from core.store import Store
    with Store(db) as store:
        c = store.conn
        c.execute("INSERT INTO dirs(path) VALUES (?)", ("C:/Synthetic/MemoryTest",))
        key = c.execute("SELECT dir_id FROM dirs LIMIT 1").fetchone()[0]
        c.executemany("INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at) "
                      "VALUES (?,?,?,128,?,X'','text',1)", (
                          (i+1, key, f"syntheticword-needle{i:05}.txt", i+1) for i in range(10_000)))
        store.set_meta("symbols_backfilled", "1")
        store.commit()
        nameindex._build(store)


@contextmanager
def devtools(port):
    def page():
        try:
            with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=.6) as response:
                return next((p["webSocketDebuggerUrl"] for p in json.load(response)
                             if "/minimal.html" in p.get("url", "")), None)
        except (OSError, ValueError):
            return None
    conn = websocket.create_connection(wait_for(page), timeout=5, suppress_origin=True)
    identifier = 0

    def evaluate(expression):
        nonlocal identifier
        identifier += 1
        conn.send(json.dumps({"id": identifier, "method": "Runtime.evaluate",
                              "params": {"expression": expression, "returnByValue": True}}))
        while True:
            response = json.loads(conn.recv())
            if response.get("id") != identifier:
                continue
            result = response.get("result", {})
            if "exceptionDetails" in result or "error" in response:
                raise RuntimeError(str(result)[:300])
            return result.get("result", {}).get("value")
    try:
        yield evaluate
    finally:
        conn.close()


def query_ui(evaluate, needle):
    js = f"document.getElementById('q').value='{needle}';document.getElementById('q').dispatchEvent(new Event('input',{{bubbles:true}})); true"
    assert evaluate(js)
    return wait_for(lambda: evaluate(f"Array.from(document.querySelectorAll('#grid .card .name')).map(x=>x.textContent).find(x=>x.includes('{needle}')) || ''"))


def once(exe, base, mode, label, quiet, wait_hidden):
    home = base.parent / label
    home.mkdir()
    shutil.copyfile(base, home/"index.db")
    for p in base.parent.glob(base.name + ".nameidx*"):
        shutil.copyfile(p, home/p.name)
    (home/"window.txt").write_text(f"100 100 920 720 0 0 {int(quiet)}")
    port, devport = free_port(), free_port()
    env = {k:v for k,v in os.environ.items() if not k.startswith("AUTOFIND_")}
    env.update(AUTOFIND_HOME=str(home), AUTOFIND_PORT=str(port), AUTOFIND_HIDDEN="0",
               AUTOFIND_NO_TRAY="1", AUTOFIND_NO_HOTKEY="1", AUTOFIND_SHELL_DEBUG="1",
               AUTOFIND_WEBVIEW_IDLE_MEMORY=mode,
               AUTOFIND_NATIVE_FUZZY="1", AUTOFIND_BOUNDED_NAME_MEMORY="1",
               AUTOFIND_EMBEDDER="hashing",
               PYTHON=str(Path(sys.executable).with_name("pythonw.exe")),
               WEBVIEW2_USER_DATA_FOLDER=str(home/"wv"),
               WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=f"--remote-debugging-port={devport}")
    assert Path(env["PYTHON"]).is_file()
    log = home/"shell.log"
    with log.open("wb") as stream:
        handle = subprocess.Popen([str(exe)], cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
                                  stderr=stream, creationflags=subprocess.CREATE_NO_WINDOW)
        process = psutil.Process(handle.pid)

        def log_text():
            return log.read_text(encoding="utf-8", errors="replace")

        def ready():
            try:
                with urlopen(f"http://127.0.0.1:{port}/api/ready", timeout=.6) as resp:
                    return json.load(resp).get("ready")
            except (OSError, ValueError):
                return False
        try:
            wait_for(ready)
            wait_for(lambda: "page-ready" in log_text())
            with devtools(devport) as evaluate:
                wait_for(lambda: evaluate("Boolean(document.getElementById('q'))"))
                evaluate("if (!document.getElementById('setup-screen').hidden) { finishOnboarding(); hideScreens(); } true")
                assert query_ui(evaluate, "needle09999")
                # An in-memory sentinel rules out a disguised page reload.
                evaluate("window.__memoryQA = 'keep-this-document'; true")
            time.sleep(.6)
            assert visible(handle.pid)
            initial = samples(process)
            hidden_rows, reopened_rows, latencies = [], [], []
            for cycle in range(2):
                previous = ["needle09999", "needle08888"][cycle]
                with devtools(devport) as evaluate:
                    assert evaluate("window.__memoryQA") == "keep-this-document"
                    evaluate("window.ipc.postMessage('hide'); true")
                wait_for(lambda: not visible(handle.pid))
                if not quiet:
                    wait_for(lambda: visible(handle.pid, "AutoFind notification"))
                    wait_for(lambda: not visible(handle.pid, "AutoFind notification"), timeout=12)
                # Disconnect remote debugging during sampling; an attached
                # inspector could prevent suspension.
                time.sleep(wait_hidden)
                assert not visible(handle.pid)
                assert ready()
                hidden_rows.append(samples(process))
                if mode != "0":
                    assert "idle-webview-low=" in log_text(), log_text()[-500:]
                started = time.monotonic()
                (home/"shell-show.flag").write_text("1")
                wait_for(lambda: visible(handle.pid))
                visible_ms = (time.monotonic()-started)*1000
                next_query = ["needle08888", "needle07777"][cycle]
                with devtools(devport) as evaluate:
                    assert evaluate("window.__memoryQA") == "keep-this-document"
                    assert evaluate("document.getElementById('q').value") == previous
                    assert evaluate(f"Array.from(document.querySelectorAll('#grid .card .name')).some(x=>x.textContent.includes('{previous}'))")
                    preserved_ms = (time.monotonic()-started)*1000
                    assert query_ui(evaluate, next_query)
                    search_ms = (time.monotonic()-started)*1000
                    assert evaluate("window.__memoryQA") == "keep-this-document"
                latencies.append({"visible_ms": round(visible_ms), "preserved_ms": round(preserved_ms),
                                  "new_query_ms": round(search_ms)})
                reopened_rows.append(samples(process))
            # Reopen immediately after a third collapse to exercise pending
            # suspend-completion races without waiting for memory measurements.
            with devtools(devport) as evaluate:
                evaluate("window.ipc.postMessage('hide'); true")
            wait_for(lambda: not visible(handle.pid))
            (home/"shell-show.flag").write_text("1")
            wait_for(lambda: visible(handle.pid))
            with devtools(devport) as evaluate:
                assert evaluate("window.__memoryQA") == "keep-this-document"
                assert query_ui(evaluate, "needle06666")
            return {"mode": mode, "quiet": quiet, "initial": initial, "hidden": hidden_rows,
                    "reopened": reopened_rows, "restore": latencies,
                    "policy_log": [s for s in log_text().splitlines() if "idle-webview-" in s]}
        finally:
            # Only children of the isolated QA launch; no ownership by name.
            try:
                owned = [process, *process.children(recursive=True)]
            except psutil.NoSuchProcess:
                owned = []
            if handle.poll() is None:
                try:
                    with devtools(devport) as evaluate:
                        evaluate("window.ipc.postMessage('quit'); true")
                except Exception:
                    pass
                try:
                    handle.wait(timeout=4)
                except subprocess.TimeoutExpired:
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
    parser.add_argument("--modes", default="0,1,1,0")
    parser.add_argument("--notification", action="store_true")
    parser.add_argument("--hidden-seconds", type=float, default=8)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="af-idle-webview-") as directory:
        db = Path(directory)/"index.db"
        os.environ["AUTOFIND_HOME"] = directory
        seed(db)
        for i, mode in enumerate(args.modes.split(",")):
            assert mode in ("0", "1", "low")
            label = f"arm-{i}"
            try:
                row = once(args.shell.resolve(), db, mode, label, not args.notification,
                           args.hidden_seconds)
                print(json.dumps(row), flush=True)
            finally:
                home = db.parent / label
                assert home.resolve().parent == db.parent.resolve()
                if home.exists():
                    shutil.rmtree(home)


if __name__ == "__main__":
    main()
