"""Read-only bridge to an installed Kensaku CLI HTTP server.

Comparison is opt-in. AutoFind starts the companion CLI only when the user
enables comparison, and stops only the process it started. Kensaku's existing
index is opened by its own read-only HTTP search surface.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .migrate import candidate_dirs

START_TIMEOUT_S = 20.0
REQUEST_TIMEOUT_S = 12.0


class KensakuCompareError(RuntimeError):
    """A stable, user-safe comparison error code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _cli_candidates() -> list[Path]:
    out: list[Path] = []
    configured = os.environ.get("KENSAKU_CLI")
    if configured:
        out.append(Path(configured).expanduser())
    for name in ("kensaku-cli.exe", "kensaku-cli"):
        found = shutil.which(name)
        if found:
            out.append(Path(found))

    appdata = os.environ.get("APPDATA")
    local = os.environ.get("LOCALAPPDATA")
    program_files = os.environ.get("ProgramFiles")
    program_files_x86 = os.environ.get("ProgramFiles(x86)")
    directories = [Path(p) for p in (appdata, local, program_files, program_files_x86) if p]
    if local:
        directories.append(Path(local) / "Programs")
    directories.extend((Path(sys.argv[0]).resolve().parent, Path(sys.executable).resolve().parent))
    for directory in directories:
        for name in ("Kensaku", "kensaku"):
            folder = directory / name
            out.extend((folder / "kensaku-cli.exe", folder / "kensaku-cli"))
            try:
                out.extend(sorted(folder.glob("kensaku-cli*.exe")))
            except OSError:
                pass

    # Development installs often keep the Kensaku GUI and its built CLI in a
    # Codex checkout instead of putting the CLI on PATH.
    codex_root = Path.home() / "Documents" / "Codex"
    if codex_root.is_dir():
        try:
            out.extend(codex_root.glob("*/*/work/kensaku/cli/target/release/kensaku-cli.exe"))
            out.extend(codex_root.glob("worktrees/*/kensaku/cli/target/release/kensaku-cli.exe"))
        except OSError:
            pass

    seen: set[Path] = set()
    unique: list[Path] = []
    for path in out:
        if path in seen:
            continue
        seen.add(path)
        if path.is_file():
            unique.append(path)
    return unique


def _data_candidates() -> list[Path]:
    configured = os.environ.get("KENSAKU_DATA_DIR")
    if configured:
        return [Path(configured).expanduser()]
    return candidate_dirs()


def _find_data_dir() -> Path | None:
    for directory in _data_candidates():
        try:
            if directory.is_dir() and (directory / "index").is_dir():
                return directory
        except OSError:
            continue
    return None


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


class KensakuComparison:
    """Owns an optional loopback server and proxies read-only search calls."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._process: subprocess.Popen | None = None
        self._base_url = ""
        self._config_dir: Path | None = None
        self._token = ""

    def status(self) -> dict:
        cli = next(iter(_cli_candidates()), None)
        data_dir = _find_data_dir()
        with self._lock:
            running = self._process is not None and self._process.poll() is None
        reason = None
        if cli is None:
            reason = "cli_not_found"
        elif data_dir is None:
            reason = "index_not_found"
        return {
            "available": reason is None,
            "running": running,
            "reason": reason,
        }

    def start(self) -> dict:
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                return self.status()
            self._clear_dead_process()
            cli = next(iter(_cli_candidates()), None)
            data_dir = _find_data_dir()
            if cli is None:
                raise KensakuCompareError("cli_not_found")
            if data_dir is None:
                raise KensakuCompareError("index_not_found")

            port = _free_loopback_port()
            env = os.environ.copy()
            env["KENSAKU_DATA_DIR"] = str(data_dir)
            creationflags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            )
            try:
                process = subprocess.Popen(
                    [str(cli), "serve", "--port", str(port)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    close_fds=True,
                    creationflags=creationflags,
                )
            except OSError as exc:
                raise KensakuCompareError("start_failed") from exc

            self._process = process
            self._config_dir = data_dir
            self._base_url = f"http://127.0.0.1:{port}"

        deadline = time.monotonic() + START_TIMEOUT_S
        token_path = data_dir / "http.token"
        while time.monotonic() < deadline:
            if process.poll() is not None:
                self.stop()
                raise KensakuCompareError("start_failed")
            try:
                token = token_path.read_text(encoding="utf-8").strip()
            except OSError:
                token = ""
            if token and self._health(token):
                with self._lock:
                    self._token = token
                return {"available": True, "running": True, "reason": None}
            time.sleep(0.1)

        self.stop()
        raise KensakuCompareError("start_timeout")

    def stop(self) -> dict:
        with self._lock:
            process = self._process
            self._process = None
            self._base_url = ""
            self._token = ""
            self._config_dir = None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        return self.status()

    def search(self, query: str, limit: int = 12) -> dict:
        if not query.strip():
            return {"results": [], "total": 0}
        with self._lock:
            process = self._process
            base_url = self._base_url
            token = self._token
        if process is None or process.poll() is not None or not token:
            raise KensakuCompareError("not_running")

        params = urlencode({"q": query, "limit": max(1, min(int(limit), 50))})
        request = Request(
            f"{base_url}/search?{params}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        try:
            with urlopen(request, timeout=REQUEST_TIMEOUT_S) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (OSError, URLError, TimeoutError, ValueError) as exc:
            raise KensakuCompareError("search_failed") from exc
        if not isinstance(payload, dict) or payload.get("error"):
            raise KensakuCompareError("search_failed")
        rows = payload.get("results")
        if not isinstance(rows, list):
            raise KensakuCompareError("search_failed")
        return {
            "results": [row for row in rows if isinstance(row, dict)],
            "total": max(0, int(payload.get("total", len(rows)) or 0)),
        }

    def _health(self, token: str) -> bool:
        request = Request(
            f"{self._base_url}/health",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        try:
            with urlopen(request, timeout=0.5) as response:
                payload = json.loads(response.read().decode("utf-8"))
            return response.status == 200 and isinstance(payload, dict) and not payload.get("error")
        except (OSError, URLError, TimeoutError, ValueError):
            return False

    def _clear_dead_process(self) -> None:
        if self._process is None or self._process.poll() is not None:
            self._process = None
            self._base_url = ""
            self._token = ""
            self._config_dir = None


COMPARISON = KensakuComparison()
atexit.register(COMPARISON.stop)
