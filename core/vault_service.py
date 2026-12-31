"""Read-only vault status and index sealing queries."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from urllib.parse import quote

from . import vault

SEAL_STATE: dict = {
    "working": False, "action": None, "done": 0, "total": 0,
    "stage": "", "error": None,
}
SEAL_LOCK = threading.Lock()


def store_sealed(db_path: str | Path) -> bool:
    """Return the persisted sealed flag without opening a writable database."""
    try:
        conn = sqlite3.connect(f"file:{quote(str(db_path))}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = 'sealed'").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return bool(row) and row[0] == "1"


def status_report(home: Path, db_path: str | Path, passphrase_env_set: bool) -> dict:
    """Build the existing secret-free vault status response."""
    mode = vault.key_mode(home)
    key = vault.key_path(home)
    payload = {
        "mode": mode,
        "present": bool(mode),
        "key": str(key),
        "loaded": vault.current() is not None,
        "passphrase_env": passphrase_env_set,
        "sealed": store_sealed(db_path),
        "kdf": None,
    }
    if mode == "passphrase":
        # The header is JSON before the first space. Bound the read so a
        # damaged key file cannot make this status request unbounded.
        try:
            with open(key, "rb") as handle:
                head = handle.read(256)
            raw_header = head[len(vault.KEY_MAGIC_V2):].partition(b" ")[0]
            header = json.loads(raw_header.decode("utf-8"))
            if isinstance(header, dict) and isinstance(header.get("kdf"), str):
                payload["kdf"] = header["kdf"]
        except (OSError, ValueError, UnicodeDecodeError):
            pass
    return payload


def seal_status(home: Path, db_path: str | Path) -> dict:
    """Return the persisted seal state and one consistent progress snapshot."""
    with SEAL_LOCK:
        seal = dict(SEAL_STATE)
    return {
        "sealed": store_sealed(db_path),
        "key_present": vault.is_enabled(home),
        "working": seal["working"],
        "action": seal["action"],
        "done": seal["done"],
        "total": seal["total"],
        "stage": seal["stage"],
        "error": seal["error"],
    }


def start_seal(action: str, db_path: Path, config, evict_caches) -> tuple[dict, int]:
    """Run the index seal/unseal worker while keeping progress state here."""
    with SEAL_LOCK:
        if SEAL_STATE["working"]:
            return {"working": True, "action": SEAL_STATE["action"]}, 409
        SEAL_STATE.update({
            "working": True, "action": action, "done": 0, "total": 0,
            "stage": "", "error": None,
        })

    def worker(db_path=db_path, config=config, action=action) -> None:
        store = None
        try:
            from .embed import get_embedder
            from .store import Store

            # The UI just enabled a passphrase vault and already loaded its key.
            # Reuse only the key belonging to this exact vault file; otherwise
            # require a normal unlock (e.g. passphrase environment variable).
            if vault.current_for(config.home) is None:
                vault.load(config.home)
            embedder = get_embedder("auto", config.model_dir)
            store = Store(
                db_path, embedder.name, embedder.dim, readonly=False,
                vector_backend=config.vector_backend,
            )

            def progress(done, total, stage) -> None:
                with SEAL_LOCK:
                    SEAL_STATE["done"], SEAL_STATE["total"], SEAL_STATE["stage"] = (
                        done, total, stage,
                    )

            if action == "on":
                store.seal_index(progress=progress)
            else:
                store.unseal_index(progress=progress)
        except Exception as exc:
            with SEAL_LOCK:
                SEAL_STATE["error"] = str(exc)
        finally:
            if store is not None:
                try:
                    store.close()
                except Exception:
                    pass
            try:
                evict_caches("seal")
            except Exception as exc:
                with SEAL_LOCK:
                    if SEAL_STATE["error"] is None:
                        SEAL_STATE["error"] = str(exc)
            finally:
                with SEAL_LOCK:
                    SEAL_STATE["working"] = False

    try:
        evict_caches("seal")
        threading.Thread(target=worker, daemon=True, name="af-seal").start()
    except Exception as exc:
        with SEAL_LOCK:
            SEAL_STATE["working"] = False
            SEAL_STATE["error"] = str(exc)
        raise
    return {"working": True, "action": action}, 202
