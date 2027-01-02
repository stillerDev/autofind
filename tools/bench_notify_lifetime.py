"""Isolated Windows WebView2 popup smoke and A/B, using only synthetic data.

Requires the same shell EXE for both arms. Real tray and global hotkeys are
disabled to avoid conflicting with a resident user shell. CDP and the UDF are
private to each run; no desktop capture, user profile or user index is read.
"""
from __future__ import annotations

import argparse
import base64
import collections
import contextlib
import ctypes
import json
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from ctypes import wintypes
from pathlib import Path

import psutil
import websocket

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(check, *, timeout=10, interval=.025, label="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            value = check()
            if value:
                return value
        except (OSError, ValueError, websocket.WebSocketException):
            pass
        time.sleep(interval)
    raise RuntimeError(f"timed out: {label}")


def request_json(url: str):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=.5) as response:
        return json.load(response)


def cdp(target, method, params=None):
    with contextlib.closing(websocket.create_connection(
            target["webSocketDebuggerUrl"], timeout=2, suppress_origin=True,
            http_no_proxy=["127.0.0.1"])) as ws:
        ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
        while True:
            result = json.loads(ws.recv())
            if result.get("id") == 1:
                if "error" in result:
                    raise RuntimeError(f"{method}: {result['error']}")
                return result.get("result", {})


def evaluate(target, expression):
    result = cdp(target, "Runtime.evaluate", {"expression": expression, "returnByValue": True})
    if result.get("exceptionDetails"):
        raise RuntimeError(f"JS: {result['exceptionDetails']}")
    return result.get("result", {}).get("value")


def windows(pid: int):
    result = {}
    api = ctypes.windll.user32
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    api.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    api.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    api.IsWindowVisible.argtypes = [wintypes.HWND]
    api.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]

    def visit(hwnd, _):
        owner = wintypes.DWORD()
        api.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value != pid:
            return True
        title = ctypes.create_unicode_buffer(128)
        api.GetWindowTextW(hwnd, title, len(title))
        if title.value in ("AutoFind", "AutoFind notification"):
            result[title.value] = {"hwnd": int(hwnd), "visible": bool(api.IsWindowVisible(hwnd))}
        return True

    api.EnumWindows(callback_type(visit), 0)
    return result


def memory_tree(proc):
    root = psutil.Process(proc.pid)
    ws = uss = 0
    families = collections.Counter()
    for process in [root, *root.children(recursive=True)]:
        try:
            info = process.memory_full_info()
            ws += info.rss
            uss += info.uss
            families[process.name()] += 1
        except psutil.NoSuchProcess:
            continue
    return {"ws_mib": ws / 2**20, "uss_mib": uss / 2**20, "processes": dict(families)}


class Run:
    def __init__(self, exe, home, release):
        self.home = home
        self.release = release
        self.port = port()
        self.debug = port()
        while self.debug == self.port:
            self.debug = port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.debug_base = f"http://127.0.0.1:{self.debug}"
        self.log_path = home / "shell.log"
        home.mkdir()
        (home / "onboarding.json").write_text('{"done":true}', encoding="utf-8")
        (home / "window.txt").write_text("100 100 900 710 0 0 0", encoding="utf-8")
        # A seed DB means startup can open the same real application UI but
        # never launches an initial scan of the real user's default folders.
        from core.embed import HashingEmbedder
        from core.store import Store
        embed = HashingEmbedder()
        with Store(home / "index.db", embed.name, embed.dim, ram_bm25=False) as store:
            fid = store.upsert_file(str(home / "synthetic.txt"), 12, 1, "aa" * 32, "text")
            store.replace_chunks(fid, "synthetic notification benchmark")
        env = dict(os.environ, AUTOFIND_HOME=str(home), AUTOFIND_PORT=str(self.port),
                   PYTHON=sys.executable, AUTOFIND_EMBEDDER="hashing", AUTOFIND_RAM_BM25="0",
                   AUTOFIND_NO_TRAY="1", AUTOFIND_NO_HOTKEY="1", AUTOFIND_SHELL_DEBUG="1",
                   AUTOFIND_RELEASE_NOTIFY_WEBVIEW="1" if release else "0",
                   AUTOFIND_WEBVIEW_IDLE_MEMORY="0", AUTOFIND_LAZY_WEBVIEW="0",
                   AUTOFIND_LANG="en", AUTOFIND_HIDDEN="0",
                   WEBVIEW2_USER_DATA_FOLDER=str(home / "wv"),
                   WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=f"--remote-debugging-port={self.debug}")
        # Ignore caller-specific overrides: obey only the isolated home/port.
        for key in ("AUTOFIND_DB", "AUTOFIND_FROZEN", "AUTOFIND_ICON", "AUTOFIND_WINDOWED"):
            env.pop(key, None)
        with self.log_path.open("wb") as log:
            self.proc = subprocess.Popen([str(exe)], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)

    def close(self):
        try:
            children = psutil.Process(self.proc.pid).children(recursive=True)
        except psutil.NoSuchProcess:
            children = []
        if self.proc.poll() is None:
            try:
                evaluate(self.main(), "window.ipc.postMessage('quit'); true")
                self.proc.wait(timeout=6)
            except Exception:
                self.proc.terminate()
                self.proc.wait(timeout=5)
        # Only descendants captured from this test's shell, never a global
        # process-name kill. Process objects protect against PID reuse.
        _, alive = psutil.wait_procs(children, timeout=3)
        for process in alive:
            try:
                process.terminate()
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs(alive, timeout=3)
        for process in alive:
            try:
                process.kill()
            except psutil.NoSuchProcess:
                pass
        psutil.wait_procs(alive, timeout=2)

    def log(self):
        return self.log_path.read_text(encoding="utf-8", errors="replace")

    def main(self):
        targets = request_json(self.debug_base + "/json/list")
        return next((t for t in targets if t.get("url", "").startswith(self.base + "/")), None)

    def isolated_browser(self):
        expected = str(self.home / "wv").casefold()
        for child in psutil.Process(self.proc.pid).children(recursive=True):
            try:
                if child.name().lower() == "msedgewebview2.exe":
                    args = child.cmdline()
                    if any(expected in arg.casefold() and "--user-data-dir" in arg for arg in args):
                        return True
            except psutil.NoSuchProcess:
                pass
        return False

    def startup(self):
        wait_for(lambda: request_json(self.base + "/api/ready").get("ready"), timeout=25, label="backend")
        # Never connect a debugger to an unrelated browser. Confirm our shell
        # launched the isolated UDF before looking at any CDP targets.
        wait_for(self.isolated_browser, timeout=15, label="isolated WebView profile")
        wait_for(self.main, label="main WebView")
        wait_for(lambda: "page-ready" in self.log(), label="main document")
        wait_for(lambda: self.window_visible("AutoFind"), label="main visible")

    def window_visible(self, title):
        return windows(self.proc.pid).get(title, {}).get("visible", False)

    def popup(self):
        for target in request_json(self.debug_base + "/json/list"):
            if target.get("url", "").startswith(self.base + "/"):
                continue
            try:
                if evaluate(target, "!!document.getElementById('card') && typeof window.__afNotifyRestart==='function'"):
                    return target
            except (OSError, RuntimeError, websocket.WebSocketException):
                pass
        return None

    def shown_popup(self):
        popup = self.popup()
        if popup and evaluate(popup, "generation !== null && document.getElementById('card').classList.contains('in') && Number(getComputedStyle(card).opacity) > 0.98"):
            return popup
        return None

    def hide(self):
        before = self.log().count("notify-scheduled")
        evaluate(self.main(), "window.ipc.postMessage('hide'); true")
        wait_for(lambda: self.log().count("notify-scheduled") > before, label="popup scheduled")
        wait_for(lambda: not self.window_visible("AutoFind"), label="main hidden")

    def show(self):
        (self.home / "shell-show.flag").write_text("", encoding="utf-8")
        wait_for(lambda: self.window_visible("AutoFind"), label="main reopened")

    def dismissed(self):
        state = windows(self.proc.pid).get("AutoFind notification")
        return state is None if self.release else bool(state is not None and not state["visible"])

    def click(self, popup, element):
        box = evaluate(popup, f"(()=>{{const b=document.getElementById('{element}').getBoundingClientRect();return [b.x+b.width/2,b.y+b.height/2]}})()")
        # Real WebView input through its isolated CDP channel; never move the
        # user's physical cursor or type into another application's window.
        cdp(popup, "Input.dispatchMouseEvent", {"type": "mousePressed", "x": box[0], "y": box[1], "button": "left", "clickCount": 1})
        cdp(popup, "Input.dispatchMouseEvent", {"type": "mouseReleased", "x": box[0], "y": box[1], "button": "left", "clickCount": 1})

    def screenshot(self, popup, path):
        png = cdp(popup, "Page.captureScreenshot", {"format": "png", "fromSurface": True})["data"]
        path.write_bytes(base64.b64decode(png))

    def smoke(self, output):
        started = time.monotonic()
        self.hide()
        popup = wait_for(self.shown_popup, label="first card rendered")
        first_ms = (time.monotonic() - started) * 1000
        self.screenshot(popup, output)
        wait_for(self.dismissed, label="auto-dismiss after timer")
        self.show()
        time.sleep(.35)
        started = time.monotonic()
        self.hide()
        popup = wait_for(self.shown_popup, label="second card")
        repeat_ms = (time.monotonic() - started) * 1000
        print(f"release={self.release} first_card_ms={first_ms:.1f} repeat_card_ms={repeat_ms:.1f}", flush=True)
        self.click(popup, "open")
        wait_for(lambda: self.window_visible("AutoFind"), label="popup opened main window")
        wait_for(self.dismissed, label="open dismissed popup")
        time.sleep(.35)
        self.hide()
        popup = wait_for(self.shown_popup, label="third card")
        self.click(popup, "close")
        wait_for(self.dismissed, label="explicit close")
        self.show()
        time.sleep(.35)
        # Exercise both sides of the 80/120ms positioning callbacks.
        for delay in (.020, .090):
            self.hide()
            time.sleep(delay)
            self.show()
            wait_for(self.dismissed, label="rapid reopen dismissed popup")
            time.sleep(.40)
            assert not self.window_visible("AutoFind notification")
        # Actual isolated backend restart while main is hidden.
        self.hide()
        wait_for(self.shown_popup, label="card before backend restart")
        old_pid = int((self.home / "backend.pid").read_text())
        owned = {p.pid: p for p in psutil.Process(self.proc.pid).children(recursive=True)}
        child = owned[old_pid]
        assert "core.server_cli" in " ".join(child.cmdline()) and str(self.port) in child.cmdline()
        child.terminate()
        wait_for(lambda: "backend-restarted" in self.log(), timeout=25, label="backend restart")
        wait_for(lambda: request_json(self.base + "/api/ready").get("ready"), timeout=25, label="new backend")
        wait_for(self.dismissed, label="popup ended during restart")
        self.show()
        time.sleep(.35)
        assert self.main() is not None

    def measure(self, stable_capture=None):
        started = time.monotonic()
        self.hide()
        wait_for(self.shown_popup, label="card rendered before measurement")
        card_ms = (time.monotonic() - started) * 1000
        wait_for(self.dismissed, label="auto-dismiss")
        time.sleep(.8)
        hidden = memory_tree(self.proc)
        self.show()
        time.sleep(.8)
        assert self.dismissed()
        visible = memory_tree(self.proc)
        if stable_capture is not None:
            # Render evidence AFTER both memory snapshots, allowing every
            # nested text/button transition to settle. The changing progress
            # stroke is intentionally excluded from static pixel comparison.
            self.hide()
            popup = wait_for(self.shown_popup, label="stable card capture")
            time.sleep(.25)
            self.screenshot(popup, stable_capture)
            self.click(popup, "close")
            wait_for(self.dismissed, label="capture dismissed")
        return {"release": self.release, "card_ms": card_ms, "hidden": hidden, "visible": visible}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--pairs", type=int, default=3)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    results = []
    order = [False, True] if args.smoke else [value for i in range(args.pairs) for value in (bool(i % 2), not bool(i % 2))]
    for i, release in enumerate(order):
        with tempfile.TemporaryDirectory(prefix="af-notify-test-") as tmp:
            run = Run(args.exe.resolve(), Path(tmp) / "home", release)
            try:
                run.startup()
                if args.smoke:
                    run.smoke(args.output / f"card-{int(release)}.png")
                    print(f"smoke passed release={release}", flush=True)
                else:
                    measured = run.measure(args.output / f"stable-card-{int(release)}.png" if i < 2 else None)
                    results.append(measured)
                    print(json.dumps(measured), flush=True)
            finally:
                run.close()
                (args.output / f"run-{i}.log").write_text(run.log(), encoding="utf-8")
    if results:
        for release in (False, True):
            matching = [r for r in results if r["release"] == release]
            summary = {state: {key: statistics.median(r[state][key] for r in matching)
                               for key in ("ws_mib", "uss_mib")} for state in ("hidden", "visible")}
            print(f"release={release}: {json.dumps(summary)}", flush=True)
        (args.output / "results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
