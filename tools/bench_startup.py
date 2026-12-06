"""Measure shell startup end to end from the debug timing marks.

Cold: no server on the port; the shell spawns the Python backend.
Warm: a backend already listens; the shell only builds WebView and navigates.

Each run uses an isolated AUTOFIND_HOME so the result is not polluted by the
user's index, window state, first-run flags or WebView2 profile. Only processes
started by this script are terminated; the shell publishes the backend PID so
the benchmark does not have to kill whole process trees.

The temporary homes are intentionally kept: deleting a WebView2 profile while
a child process still holds index.db is both unsafe and the reason the first
version of this benchmark failed.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHELL = ROOT / "shell-app" / "target" / "release" / "autofind-shell.exe"
MARK = re.compile(r"\[shell\] ([a-z-]+) ([\d.]+) ms")
REQUIRED = ("window-built", "splash", "navigate", "page-ready")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def listening(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def close_gracefully(proc: subprocess.Popen) -> bool:
    """Ask the shell window to close so WebView2 tears down its own children."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    found: list[int] = []

    def visit(hwnd: int, _lparam: int) -> bool:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value != proc.pid:
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        if "AutoFind" in buffer.value:
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(callback_type(visit), 0)
    for hwnd in found:
        user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
    if not found:
        return False
    try:
        proc.wait(timeout=5)
        return True
    except subprocess.TimeoutExpired:
        return False


def stop_proc(proc: subprocess.Popen | None) -> None:
    """Stop a direct child. The backend has its own PID file and is stopped
    separately, so no broad process-tree kill is needed."""
    if proc is None or proc.poll() is not None:
        return
    if close_gracefully(proc):
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def stop_pidfile(home: Path) -> None:
    """Stop a backend spawned by the shell, using the PID it published."""
    path = home / "backend.pid"
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return
    if pid <= 0 or pid == os.getpid():
        return
    try:
        os.kill(pid, signal.SIGTERM if hasattr(signal, "SIGTERM") else 15)
    except (OSError, ProcessLookupError):
        pass


def run_once(home: Path, port: int, warm: bool, python: str) -> dict:
    home.mkdir(parents=True, exist_ok=True)
    log_path = home / "shell.stderr.log"
    env = dict(os.environ)
    env.update({
        "AUTOFIND_HOME": str(home),
        "AUTOFIND_PORT": str(port),
        "AUTOFIND_NO_TRAY": "1",
        "AUTOFIND_NO_HOTKEY": "1",
        "AUTOFIND_SHELL_DEBUG": "1",
        "PYTHON": python,
        # WebView2 otherwise uses a profile next to the release exe, which can
        # be locked by a previous run and make build() look like a hang.
        "WEBVIEW2_USER_DATA_FOLDER": str(home / "WebView2"),
    })
    backend = None
    if warm:
        backend = subprocess.Popen(
            [python, "-m", "core.cli", "serve", "--no-browser", "--port", str(port)],
            cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not listening(port):
            time.sleep(0.05)
        if not listening(port):
            stop_proc(backend)
            raise RuntimeError("warm backend did not start")

    lines: queue.SimpleQueue[str] = queue.SimpleQueue()
    shell = subprocess.Popen(
        [str(SHELL)], cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, text=True, bufsize=1,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
    )

    def drain() -> None:
        assert shell.stderr is not None
        with log_path.open("w", encoding="utf-8") as log:
            for line in shell.stderr:
                log.write(line)
                log.flush()
                lines.put(line)
        lines.put("__EOF__")

    threading.Thread(target=drain, daemon=True).start()
    marks: dict[str, float] = {}
    epoch: int | None = None
    deadline = time.monotonic() + 25
    try:
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=0.2)
            except queue.Empty:
                continue
            if line == "__EOF__":
                break
            found = MARK.search(line)
            if found:
                marks[found.group(1)] = float(found.group(2))
            epoch_match = re.search(r"main-enter epoch_ms=(\d+)", line)
            if epoch_match:
                epoch = int(epoch_match.group(1))
            if all(name in marks for name in REQUIRED):
                break
    finally:
        stop_proc(shell)
        if backend is not None:
            stop_proc(backend)
        else:
            stop_pidfile(home)

    missing = [name for name in REQUIRED if name not in marks]
    if missing:
        raise RuntimeError(
            f"missing timing marks {missing}; got {marks}; see {log_path}"
        )
    result = {name: marks[name] for name in REQUIRED}
    if "backend-up" in marks:
        result["backend-up"] = marks["backend-up"]
    result["epoch_ms"] = epoch
    result["home"] = str(home)
    result["log"] = str(log_path)
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--python", default=sys.executable)
    args = parser.parse_args()
    if not SHELL.is_file():
        raise SystemExit(f"missing {SHELL}; build it first")

    report: dict[str, object] = {
        "shell": str(SHELL),
        "python": args.python,
        "runs": args.runs,
    }
    for warm in (False, True):
        samples = []
        for _index in range(args.runs):
            tmp = Path(tempfile.mkdtemp(prefix="autofind-startup-"))
            samples.append(run_once(tmp / "home", free_port(), warm, args.python))
        key = "warm" if warm else "cold"
        report[key] = {
            "samples": samples,
            "median": {
                name: round(statistics.median([run[name] for run in samples]), 1)
                for name in REQUIRED
            },
        }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
