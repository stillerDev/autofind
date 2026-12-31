"""Read-only bridge to an installed Kensaku CLI HTTP server.

Comparison is opt-in. AutoFind starts the companion CLI only when the user
enables comparison, and stops only the process it started. Kensaku's existing
index is opened by its own read-only HTTP search surface.
"""

from __future__ import annotations

import atexit
import json
import mmap
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .migrate import candidate_dirs

START_TIMEOUT_S = 20.0
REQUEST_TIMEOUT_S = 12.0
MAX_SEARCH_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_HEALTH_RESPONSE_BYTES = 64 * 1024
MAX_TOKEN_BYTES = 4096


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # The companion is local-only. A redirect must never forward its bearer
        # token or the user's search query to another listener.
        return None


def _local_json(request: Request, timeout: float, limit: int):
    # Explicitly ignore HTTP_PROXY/HTTPS_PROXY; even a bad NO_PROXY setting
    # cannot send a private local search to a proxy.
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    with opener.open(request, timeout=timeout) as response:
        if response.status != 200:
            raise ValueError("companion returned non-200")
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("companion response too large")
        return json.loads(raw.decode("utf-8"))


def _read_token(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_TOKEN_BYTES + 1)
        if len(raw) > MAX_TOKEN_BYTES:
            return ""
        token = raw.decode("ascii").strip()
        return token if token and all(0x21 <= ord(ch) <= 0x7e for ch in token) else ""
    except (OSError, UnicodeError):
        return ""


class KensakuCompareError(RuntimeError):
    """A stable, user-safe comparison error code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _is_cli_binary(path: Path) -> bool:
    """Check executable structure without running a program on settings open."""
    try:
        if not path.is_file() or path.name.lower() not in {"kensaku-cli", "kensaku-cli.exe", "kensaku-cli-windows-x86_64.exe", "kensaku-cli-windows-aarch64.exe"}:
            return False
        with path.open("rb") as stream:
            head = stream.read(64)
            if os.name == "nt":
                if len(head) != 64 or head[:2] != b"MZ":
                    return False
                offset = int.from_bytes(head[60:64], "little")
                if not 64 <= offset <= 1024 * 1024:
                    return False
                stream.seek(offset)
                valid = stream.read(4) == b"PE\x00\x00"
            else:
                valid = os.access(path, os.X_OK) and head[:4] in {
                    b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe",
                }
            # The released/locally built Rust CLI embeds its program name and
            # data-dir setting. A renamed unrelated executable is not enough.
            if not valid or not 0 < path.stat().st_size <= 256 * 1024 * 1024:
                return False
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as binary:
                return (binary.find(b"KENSAKU_DATA_DIR") >= 0
                        and (binary.find(b"kensaku-cli") >= 0 or binary.find(b"kensaku_cli") >= 0))
    except (OSError, ValueError):
        return False


def _cli_candidates() -> list[Path]:
    out: list[Path] = []
    configured = os.environ.get("KENSAKU_CLI")
    if configured:
        # Portable/development builds can be explicitly configured. Do not
        # infer an installed app from an arbitrary old source worktree.
        out.append(Path(configured).expanduser())
    for name in ("kensaku-cli.exe", "kensaku-cli", "kensaku-cli-windows-x86_64.exe", "kensaku-cli-windows-aarch64.exe"):
        found = shutil.which(name)
        if found:
            out.append(Path(found))

    local = os.environ.get("LOCALAPPDATA")
    directories = [Path(p) for p in (os.environ.get("APPDATA"), local,
                   os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")) if p]
    if local:
        directories.append(Path(local) / "Programs")
    for directory in directories:
        for name in ("Kensaku", "kensaku"):
            folder = directory / name
            out.extend(folder / name for name in ("kensaku-cli.exe", "kensaku-cli",
                       "kensaku-cli-windows-x86_64.exe", "kensaku-cli-windows-aarch64.exe"))

    seen: set[Path] = set()
    unique: list[Path] = []
    for path in out:
        try:
            path = path.resolve(strict=True)
        except OSError:
            continue
        if path not in seen and _is_cli_binary(path):
            seen.add(path)
            unique.append(path)
    return unique


def _data_candidates() -> list[Path]:
    configured = os.environ.get("KENSAKU_DATA_DIR")
    if configured:
        return [Path(configured).expanduser()]
    return candidate_dirs()


def _find_data_dir() -> Path | None:
    # Kensaku's Tantivy index has a metadata manifest, unlike AutoFind's
    # SQLite index. Do not read indexed documents or authentication tokens.
    for directory in _data_candidates():
        try:
            meta = directory / "index" / "meta.json"
            with meta.open("rb") as stream:
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                continue
            payload = json.loads(raw)
            if (isinstance(payload, dict) and isinstance(payload.get("schema"), list)
                    and bool(payload["schema"]) and isinstance(payload.get("segments"), list)):
                return directory.resolve(strict=True)
        except (OSError, ValueError, UnicodeError):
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
        data_dir = _find_data_dir() if cli is not None else None
        with self._lock:
            running = bool(self._token) and self._process is not None and self._process.poll() is None
        reason = None
        if cli is None:
            reason = "cli_not_found"
        elif data_dir is None:
            reason = "index_not_found"
        return {
            "installed": cli is not None,
            "available": reason is None,
            "running": running,
            "reason": reason,
        }

    def start(self) -> dict:
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                if not self._token:
                    raise KensakuCompareError("start_in_progress")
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
            base_url = f"http://127.0.0.1:{port}"
            self._base_url = base_url

        deadline = time.monotonic() + START_TIMEOUT_S
        token_path = data_dir / "http.token"
        try:
            while time.monotonic() < deadline:
                with self._lock:
                    if self._process is not process or process.poll() is not None:
                        raise KensakuCompareError("start_failed")
                token = _read_token(token_path)
                if token and self._health(base_url, token):
                    with self._lock:
                        if self._process is not process or process.poll() is not None:
                            raise KensakuCompareError("start_failed")
                        self._token = token
                    return {"installed": True, "available": True, "running": True, "reason": None}
                time.sleep(0.1)
            raise KensakuCompareError("start_timeout")
        except BaseException:
            # A stale start must not stop (or overwrite) the replacement child
            # selected by a later start after an explicit stop.
            self._close_process(expected=process)
            raise

    def _close_process(self, expected: subprocess.Popen | None = None) -> None:
        with self._lock:
            process = self._process
            if expected is not None and process is not expected:
                return
            # Keep ownership and the same lock until the child has exited.
            # Otherwise a concurrent start can race the previous termination.
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
            self._clear_dead_process()

    def close(self) -> None:
        """Stop the owned child without rescanning installed apps or indexes."""
        self._close_process()

    def stop(self) -> dict:
        self.close()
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
            payload = _local_json(request, REQUEST_TIMEOUT_S, MAX_SEARCH_RESPONSE_BYTES)
        except (OSError, URLError, TimeoutError, ValueError) as exc:
            raise KensakuCompareError("search_failed") from exc
        if not isinstance(payload, dict) or payload.get("error"):
            raise KensakuCompareError("search_failed")
        rows = payload.get("results")
        if not isinstance(rows, list):
            raise KensakuCompareError("search_failed")
        total = payload.get("total", len(rows))
        if not isinstance(total, int) or isinstance(total, bool) or total < 0:
            raise KensakuCompareError("search_failed")
        with self._lock:
            if self._process is not process or process.poll() is not None:
                raise KensakuCompareError("not_running")
        return {
            "results": [row for row in rows if isinstance(row, dict)],
            "total": total,
        }

    def _health(self, base_url: str, token: str) -> bool:
        request = Request(
            f"{base_url}/health",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        try:
            payload = _local_json(request, 0.5, MAX_HEALTH_RESPONSE_BYTES)
            return isinstance(payload, dict) and not payload.get("error")
        except (OSError, URLError, TimeoutError, ValueError):
            return False

    def _clear_dead_process(self) -> None:
        if self._process is None or self._process.poll() is not None:
            self._process = None
            self._base_url = ""
            self._token = ""
            self._config_dir = None


COMPARISON = KensakuComparison()
atexit.register(COMPARISON.close)
