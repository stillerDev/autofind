"""Keys on disk: owner-only permissions and DPAPI wrapping.

Two different problems, both about a key file sitting next to the ciphertext
it protects:

* **Permissions.** `chmod(0o600)` is the POSIX answer; on Windows the mode
  bits only carry the read-only flag, so the real restriction is an ACL. The
  ACL is tightened with `icacls` (inheritance removed, one grant to the
  current user) and a failure is not fatal — the parent directory under
  `%LOCALAPPDATA%` is already per-user on a default install, and refusing to
  start over a permission tweak would be worse than the tweak not landing.
* **Wrapping.** A key file copied to another machine must be useless. DPAPI
  binds the wrapped blob to the Windows account, so a stolen folder (backup,
  sync client, another disk) yields nothing without that account. The
  plaintext form is still read for backward compatibility and rewritten in
  the wrapped form on first use.

Neither measure defends against code running as the same user — nothing at
this layer can. What it removes is the "copy the directory, read everything"
class of failure, which is exactly what an encrypted store is for.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

# Prefix for a DPAPI-wrapped key. Anything else is either a legacy raw key
# (32 bytes) or not a key at all.
DPAPI_MAGIC = b"AFSK1"
_ENTROPY = "autofind.secret.v1"


def restrict(path: str | Path) -> bool:
    """Make a file owner-only. Returns True when the restriction was applied."""
    path = Path(path)
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
            return True
        except OSError:
            return False
    user = os.environ.get("USERNAME") or ""
    if not user:
        return False
    try:
        # /inheritance:r drops inherited ACEs, /grant:r replaces the file's
        # own with one full-control entry for this account.
        result = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
            capture_output=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def write_private(path: str | Path, data: bytes) -> None:
    """Write a key file with owner-only permissions from the first byte.

    The file is created exclusively with mode 0600 where the OS honours it,
    so there is no window in which it exists world-readable; then the ACL is
    tightened on Windows and the content is flushed before the rename.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    restrict(path)


def wrap(data: bytes) -> bytes:
    """DPAPI-wrap on Windows; a plain marker elsewhere (no OS equivalent)."""
    if os.name != "nt":
        return data
    from .vault import dpapi_protect

    try:
        return DPAPI_MAGIC + dpapi_protect(data, _ENTROPY)
    except Exception as exc:
        # Writing a raw AES key to disk when DPAPI fails silently downgrades
        # the guarantee. Fail closed instead: the caller can report the error.
        raise OSError(f"could not protect the key with DPAPI: {exc}") from exc


def unwrap(blob: bytes) -> bytes | None:
    """Reverse `wrap`. None means "this is not a key we can read"."""
    if blob.startswith(DPAPI_MAGIC):
        if os.name != "nt":
            return None
        from .vault import dpapi_unprotect

        try:
            return dpapi_unprotect(blob[len(DPAPI_MAGIC):], _ENTROPY)
        except Exception:
            return None
    return blob if len(blob) == 32 else None


def is_wrapped(blob: bytes) -> bool:
    return blob.startswith(DPAPI_MAGIC)


def read_key(path: str | Path) -> tuple[bytes | None, bool]:
    """(key, needs_rewrite). A legacy raw key is reported for migration."""
    path = Path(path)
    if not path.exists():
        return None, False
    try:
        blob = path.read_bytes()
    except OSError:
        return None, False
    key = unwrap(blob)
    if key is None:
        return None, False
    legacy = not is_wrapped(blob) and sys.platform == "win32"
    return key, legacy
