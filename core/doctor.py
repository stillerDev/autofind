"""Environment and bundle check.

The plan promises a <=150 MB installer and the document itself lists 120 MB of
e5 weights, so the number is worth measuring rather than assuming. `doctor`
prints what is actually present, what each missing piece would add, and whether
the sum still fits the budget.
"""

from __future__ import annotations

import json
import platform
import sqlite3
import sys
from pathlib import Path
from typing import NotRequired, TypedDict

from .__version__ import __version__
from .config import IndexConfig
from .embed import get_embedder, get_visual_embedder
from .ocr import engine_report
from .privacy import describe as describe_privacy
from .store import Store
from .vectors import pack_path as vector_pack_path

BUDGET_MB = 150


class BundlePart(TypedDict):
    part: str
    mb: float
    kind: str
    download_mb: NotRequired[float]
    note: NotRequired[str]

# Rough sizes of the parts that always ship. The Python runtime is an embedded
# distribution (~15 MB zipped), numpy and Pillow are wheels, onnxruntime is the
# heavy one. Measured on the build machine, not guessed from memory.
RUNTIME_PARTS = (
    ("python-embed", 15, "runtime"),
    ("numpy", 18, "runtime"),
    ("pillow", 4, "runtime"),
    ("winrt bindings", 3, "runtime"),
    ("onnxruntime", 50, "optional: only with e5/CLIP"),
    ("app code + web", 1, "runtime"),
)


def _dir_size(path: Path) -> int:
    try:
        if not path.exists():
            return 0
        if path.is_file():
            return path.stat().st_size
        total = 0
        for item in path.rglob("*"):
            try:
                if item.is_file():
                    total += item.stat().st_size
            except OSError:
                continue  # one unreadable file must not fail the whole doctor
        return total
    except OSError:
        return 0


def _model_files(model_dir: Path) -> dict:
    if not model_dir.exists():
        return {}
    found = {}
    for item in sorted(model_dir.rglob("*")):
        if item.is_file():
            found[str(item.relative_to(model_dir))] = item.stat().st_size
    return found


def estimate_bundle(config: IndexConfig, include_onnx: bool = True) -> dict:
    parts: list[BundlePart] = []
    for name, size, kind in RUNTIME_PARTS:
        if name == "onnxruntime" and not include_onnx:
            continue
        parts.append({"part": name, "mb": size, "kind": kind})

    manifest_path = Path(__file__).resolve().parent.parent / "models" / "manifest.json"
    manifest = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")).get("models", {})

    present = _model_files(config.model_dir)
    download_mb = 0.0
    for name, meta in manifest.items():
        actual = sum(size for path, size in present.items() if name.split("-")[0] in path.lower())
        mb = round(actual / 1048576, 1) if actual else float(meta.get("size_mb") or 0)
        # Only weights actually shipped inside the installer belong in the
        # 150 MB budget. The rest are fetched on first use: adding all four
        # declared sizes (120+280+22+100) made `fits` permanently False.
        bundled = bool(meta.get("bundled", False))
        if bundled:
            part_mb = mb
            kind = "present" if actual else "bundle"
            download = 0.0
        else:
            part_mb = 0.0
            kind = "download (on disk)" if actual else "download on first use"
            download = mb
            download_mb = round(download_mb + mb, 1)
        parts.append(
            {
                "part": f"model:{name}",
                "mb": part_mb,
                "kind": kind,
                "download_mb": download,
                "note": meta.get("role", ""),
            }
        )

    total = round(sum(part["mb"] for part in parts), 1)
    return {
        "parts": parts,
        "total_mb": total,
        "download_mb": download_mb,
        "budget_mb": BUDGET_MB,
        "fits": total <= BUDGET_MB,
        "over_by_mb": round(max(0.0, total - BUDGET_MB), 1),
    }


def _app_report() -> dict:
    """Is the desktop window actually possible here?

    Without pywebview the app silently falls back to a browser tab, which is a
    different product. Better to say so than to let someone wonder why it looks
    like a website.
    """
    from .app import available

    window = available()
    out: dict[str, bool | str | None] = {
        "window": window,
        "tray": False,
        "hotkey": False,
        "version": None,
    }
    try:
        import importlib.metadata as metadata

        out["version"] = metadata.version("pywebview")
    except Exception:
        pass
    if window:
        for module, key in (("pystray", "tray"), ("pynput", "hotkey")):
            try:
                __import__(module)
                out[key] = True
            except Exception:
                out[key] = False
    return out


def _verify_text_sample(conn: sqlite3.Connection, sample: int, problems: list[str]) -> int:
    """Uniform random sample without keeping multiple content blobs in memory."""
    import hashlib

    from . import vault as vault_mod
    from .store import _row_slice

    verified = 0
    # Rank only lightweight rowids, letting SQLite use the covering PK index.
    # Pin a single read snapshot: a concurrent writer must not change or remove
    # a sampled row between the random selection and the individual blob fetch.
    conn.execute("BEGIN")
    try:
        rowids = conn.execute(
            "SELECT rowid FROM file_texts ORDER BY RANDOM() LIMIT ?", (sample,)
        ).fetchall()
        for (rowid,) in rowids:
            row = conn.execute(
                "SELECT hash, raw_len, block_size, offsets, data FROM file_texts WHERE rowid=?",
                (rowid,),
            ).fetchone()
            try:
                if vault_mod.Vault.is_sealed(row["data"]):
                    continue  # preserve legacy sealed diagnostic behavior
                # A one-time scan must not evict ordinary search's hot snippets.
                text = _row_slice(row, 0, int(row["raw_len"]), admit_blocks=False)
                if not text:
                    problems.append(
                        f"stored text for {bytes(row['hash'])[:12].hex()}… cannot be inflated"
                    )
                    break
                digest = hashlib.sha256(text.encode("utf-8")).digest()
                del text
                if digest != row["hash"]:
                    problems.append(
                        f"stored text no longer matches its hash {bytes(row['hash'])[:12].hex()}…"
                    )
                    break
                verified += 1
            finally:
                del row  # retire the blob before fetching the next sampled row
    finally:
        conn.rollback()  # release the owned read snapshot, including on failure
    return verified


def self_test(db_path, sample: int = 20, model_dir: Path | None = None) -> dict:
    """A bounded integrity check, meant to run at startup.

    Full verification of every stored text would cost seconds on a 100k-file
    index, which is too much before the first query. Instead:

    * `PRAGMA quick_check` — SQLite's own page-level corruption scan;
    * structural counts: chunks pointing at vanished files, chunks on files
      whose text was never stored, and the refcount invariant that every
      live `text_hash` resolves to a `file_texts` row;
    * a sampled hash check: re-hash up to `sample` plaintext blobs and
      compare against the content-address key. Sealed rows are skipped —
      their "hash" covers the ciphertext and the blob is encrypted anyway.
    """
    result: dict = {"path": str(db_path), "ok": True, "problems": [], "checks": {}}
    db_path = Path(db_path)
    if not db_path.is_file():
        result["ok"] = False
        result["problems"].append("no index file")
        return result
    try:
        # The embedder name must match the index's, or Store._check_embedder
        # refuses the open and the check reports a false "cannot open".
        from .config import default_home as _default_home
        from .embed import get_embedder as _get_embedder

        # A custom AUTOFIND_HOME/index must open with *its* embedder, not the
        # one in the default home — otherwise every check reports "cannot open".
        # db_path normally lives at <home>/index.db, so derive from it when the
        # caller did not pass an explicit model directory.
        if model_dir is None:
            beside = db_path.parent / "models"
            model_dir = beside if beside.is_dir() else (_default_home() / "models")
        embedder = _get_embedder("auto", model_dir)
        store = Store(db_path, embedder.name, embedder.dim, readonly=True, ram_bm25=False)
    except Exception as exc:
        return {"path": str(db_path), "ok": False,
                "problems": [f"cannot open: {type(exc).__name__}: {exc}"], "checks": {}}
    try:
        conn = store.conn
        quick = conn.execute("PRAGMA quick_check").fetchone()[0]
        result["checks"]["quick_check"] = quick
        if quick != "ok":
            result["problems"].append(f"quick_check: {quick}")

        orphan_chunks = conn.execute(
            "SELECT COUNT(*) FROM chunks c WHERE NOT EXISTS "
            "(SELECT 1 FROM files f WHERE f.id = c.file_id)"
        ).fetchone()[0]
        result["checks"]["orphan_chunks"] = orphan_chunks
        if orphan_chunks:
            result["problems"].append(f"{orphan_chunks} chunks point at deleted files")

        textless = conn.execute(
            "SELECT COUNT(*) FROM chunks c JOIN files f ON f.id = c.file_id "
            "WHERE f.text_hash IS NULL"
        ).fetchone()[0]
        result["checks"]["chunks_without_text"] = textless
        if textless:
            result["problems"].append(
                f"{textless} chunks on files with no stored text (re-index these)"
            )

        dangling = conn.execute(
            "SELECT COUNT(*) FROM files f LEFT JOIN file_texts t ON t.hash = f.text_hash "
            "WHERE f.text_hash IS NOT NULL AND t.hash IS NULL"
        ).fetchone()[0]
        result["checks"]["dangling_text_refs"] = dangling
        if dangling:
            result["problems"].append(f"{dangling} files reference missing texts")

        # Sampled hash verification: the content address must still match the
        # bytes. One bad row here means the db or the disk corrupted data.
        result["checks"]["hashes_verified"] = _verify_text_sample(conn, sample, result["problems"])
    finally:
        store.close()
    result["ok"] = not result["problems"]
    return result


def collect(config: IndexConfig, db_path: Path | None = None) -> dict:
    db_path = db_path or config.db_path
    text_embedder = get_embedder("auto", config.model_dir)
    visual = get_visual_embedder(config.model_dir)

    index = {"path": str(db_path), "exists": db_path.exists(), "bytes": 0, "files": 0,
             "chunks": 0, "images": 0, "vectors": 0, "backend": None, "pack_bytes": 0,
             "sealed": False, "vault_key": False}
    if db_path.exists():
        index["bytes"] = db_path.stat().st_size
        try:
            store = Store(db_path, text_embedder.name, text_embedder.dim, readonly=True,
                          vector_backend=config.vector_backend)
            try:
                stats = store.stats()
                index["backend"] = store.vector_backend
                index["sealed"] = bool(store.sealed)
            finally:
                store.close()
            index.update({key: stats[key] for key in ("files", "chunks", "images", "ocr_images", "vectors")})
            pack = vector_pack_path(db_path)
            if pack.exists():
                index["pack_bytes"] = pack.stat().st_size
        except Exception as exc:  # a broken db must not crash doctor
            index["error"] = f"{type(exc).__name__}: {exc}"
        index["vault_key"] = (config.home / "vault.key").exists()

    return {
        "version": __version__,
        "python": sys.version.split()[0],
        "platform": f"{platform.system()} {platform.release()}",
        "exe": sys.executable,
        "index": index,
        "text_embedder": text_embedder.name,
        "visual_embedder": visual.name,
        "visual_supports_text": bool(getattr(visual, "supports_text", False)),
        "ocr": engine_report(config.ocr_languages),
        "app": _app_report(),
        "privacy": {"enabled": config.privacy, **describe_privacy()},
        "models_dir": str(config.model_dir),
        "models": dict(_model_files(config.model_dir).items()),
        "bundle": estimate_bundle(config),
    }


def format_report(data: dict) -> str:
    index = data["index"]
    ocr = data["ocr"]
    privacy = data["privacy"]
    bundle = data["bundle"]

    lines = [
        f"autofind      {data['version']}",
        f"python       {data['python']}  ({data['platform']})",
        "",
        f"index        {index['path']}",
        f"             {index['bytes'] / 1048576:.1f} MB · "
        f"{index.get('files', 0)} files · {index.get('chunks', 0)} chunks · "
        f"{index.get('images', 0)} images",
        f"vectors      {index.get('vectors', 0)} · backend {index.get('backend') or '—'}"
        + (f" · pack {index['pack_bytes'] / 1048576:.0f} MB" if index.get("pack_bytes") else ""),
        "",
        f"text         {data['text_embedder']}",
        f"visual       {data['visual_embedder']}"
        + ("" if data["visual_supports_text"] else "   (no text-to-image: run `autofind clip`)"),
        f"ocr          {ocr['active'] or 'none'}"
        + (f"   available: {', '.join(ocr['available'])}" if ocr["available"] else ""),
        f"ocr cjk      {', '.join(ocr.get('cjk', {}).get('scripts') or []) or 'none'}"
        + (f"   via {', '.join(ocr['cjk']['engines'])}" if ocr.get("cjk", {}).get("engines") else ""),
        f"ocr langs    {ocr.get('supported_languages', 0)} readable"
        + (f"   models: {', '.join(ocr['coverage']['models'])}"
           if ocr.get("coverage", {}).get("models") else "")
        + (f"   packs: {', '.join(ocr['coverage']['windows'])}"
           if ocr.get("coverage", {}).get("windows") else ""),
        "",
        f"app window   {'yes' if data['app']['window'] else 'no (browser fallback)'}"
        + (f"   pywebview {data['app']['version']}" if data["app"].get("version") else "")
        + ("   tray" if data["app"]["tray"] else "")
        + ("   hotkey" if data["app"]["hotkey"] else ""),
        "",
        f"privacy      {'on' if privacy['enabled'] else 'OFF'}"
        f"   {len(privacy['sensitive_dirs'])} dirs, {len(privacy['sensitive_files'])} file patterns",
        f"encryption   {'AES-256-GCM (paranoid)' if index.get('sealed') else 'off'}"
        + ("" if index.get("sealed") or not index.get("vault_key")
           else "   vault.key present but index is open — run `autofind seal on`"),
        "",
        f"bundle       {bundle['total_mb']:.1f} MB of {bundle['budget_mb']} MB budget"
        + ("  fits" if bundle["fits"] else f"  over by {bundle['over_by_mb']:.1f} MB"),
    ]
    for part in bundle["parts"]:
        lines.append(f"  {part['part']:<26} {part['mb']:>7.1f} MB   {part['kind']}")
    return "\n".join(lines)
