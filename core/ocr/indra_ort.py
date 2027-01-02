"""Qualified local ORT-format cache for the pinned Indra CPU models.

No downloads or conversion occur here. The exact converted bytes, runtime
build, hardware identity and engine settings must match the qualification
fixture. The ordinary ONNX path remains the fallback.
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import platform
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

LOG = logging.getLogger(__name__)
RUNTIME = "1.32.0"
BUILD = "ORT Build Info: git-branch=HEAD, git-commit-id=adf4e9713, int4-kv-cache=1, fp8-kv-cache=1, fp4-qmoe=1, build type=Release"
MACHINE = "AMD64"
CPU = "Intel64 Family 6 Model 151 Stepping 5, GenuineIntel"
THREADS = 4
QUALIFICATION = "52eca7f0bfbcf36956565b848df087ff9d298b68129b73816206edf4d923d959"
MODELS = {
    "det.onnx": (468568, "baab2e2455efca1b6fd00943e262f9600b592542b6b83f1c40425c75aae87509"),
    "rec.onnx": (5135880, "203d1f27052c567fa7255f45483d6b5ef3326237bc364ae5d2f179d4da55e538"),
    "rec_cjk.onnx": (10258560, "f7db7a7ccfaa415911fdb44152f787956d97ce1392ee65f255b37d8cd9f48df6"),
    "rec_rtl.onnx": (4895256, "2a9aa974b004939da3aa6da19757babb98311e9fc35f41b1a13f804d878a0ffc"),
    "rec_world.onnx": (5710536, "3ceb5da9877403f84609cb905b5840e714ee0eb57e9f431b5a7dfe477c1a4bfe"),
    "script.onnx": (209440, "992b27c1c0cd0810837dddadbacf5c14bbad23465819b430824deec9fe792fa1"),
    "orient.onnx": (416384, "0a432d8ec1e02bab465ff7ada4d69379364fcd5dd94a2f286bd9f1ba18eb1931"),
}
CONFIG = {"provider": "CPUExecutionProvider", "intra_threads": THREADS,
          "inter_threads": 1, "cpu_arena": False, "optimization": "ORT_ENABLE_ALL",
          "session.use_memory_mapped_ort_model": "1",
          "session.use_ort_model_bytes_for_initializers": "1"}


def _host_matches() -> bool:
    return (sys.platform == "win32" and platform.machine() == MACHINE
            and platform.processor() == CPU)


def qualification_fields(manifest: dict) -> dict:
    """A converter may label only bytes identical to the qualified local set."""
    if not _host_matches() or manifest.get("runtime") != RUNTIME or manifest.get("build") != BUILD:
        return {}
    rows = manifest.get("models")
    if not isinstance(rows, list) or len(rows) != len(MODELS):
        return {}
    try:
        actual = {row["name"]: (row["ort_size"], row["ort_sha"]) for row in rows}
    except (TypeError, KeyError):
        return {}
    if actual != MODELS:
        return {}
    return {"format": "autofind-indra-ort-mmap-v1", "machine": MACHINE, "cpu": CPU,
            "config": CONFIG, "qualification": QUALIFICATION}


class _ReadGuard:
    """Deny writes/deletes of the mapped file while its weights are borrowed.

    ORT owns the actual mapping. This extra Windows handle guards the
    verified immutable bytes from an accidental concurrent cache rewrite.
    """
    def __init__(self, path: Path) -> None:
        from ctypes import wintypes

        self.handle: Any = None
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        self._close = kernel.CloseHandle
        self._close.argtypes = [wintypes.HANDLE]
        self._close.restype = wintypes.BOOL
        handle = create(str(path), 0x80000000, 1, None, 3, 0x80, None)
        if handle is None or handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        self.handle = handle

    def close(self) -> None:
        if self.handle is not None:
            self._close(self.handle)
            self.handle = None

    def __del__(self) -> None:
        self.close()


class _HeldSession:
    """One local reference keeps the native session and file guard alive."""
    def __init__(self, session, guard: _ReadGuard) -> None:
        self.session = session
        self.guard = guard

    def __del__(self) -> None:
        # Native session/mapping first, then release the deny-write handle.
        self.session = None
        self.guard.close()


class _MappedSession:
    """On a runtime-only ORT failure, retry the same operation through ONNX.

    A running inference keeps its own reference to _HeldSession, so the file
    guard remains until all in-flight calls using that mapped graph finish.
    """
    def __init__(self, held: _HeldSession, source: Path, threads: int, fallback: Callable) -> None:
        self._held: _HeldSession | None = held
        self._onnx: Any = None
        self._source = source
        self._threads = threads
        self._fallback = fallback
        self._lock = threading.Lock()

    def _invoke(self, method: str, *args):
        with self._lock:
            held = self._held
            ordinary = self._onnx
        if held is None:
            return getattr(ordinary, method)(*args)
        try:
            return getattr(held.session, method)(*args)
        except Exception as exc:
            with self._lock:
                if self._onnx is None:
                    LOG.warning("Indra mapped %s inference failed; using ONNX: %s", self._source.name, str(exc))
                    self._onnx = self._fallback(self._source, self._threads)
                    self._held = None
                ordinary = self._onnx
            return getattr(ordinary, method)(*args)

    def get_outputs(self):
        return self._invoke("get_outputs")

    def run(self, names, feed):
        return self._invoke("run", names, feed)


class QualifiedPack:
    def __init__(self, source: Path, cache: Path, fallback: Callable) -> None:
        self.source = source
        self.cache = cache
        self.fallback = fallback

    def session(self, path: Path, threads: int):
        """Use a verified local model or the exact ordinary ONNX loader."""
        from .indra import INDRA_ARTIFACTS, file_sha256

        guard = None
        native = None
        try:
            import onnxruntime as ort

            source = next(a for a in INDRA_ARTIFACTS if a.name == path.name and path.name in MODELS)
            if threads != THREADS or path.resolve().parent != self.source:
                raise ValueError("unqualified model directory or session options")
            if path.stat().st_size != source.bytes_expected or file_sha256(path) != source.sha256:
                raise ValueError("pinned source changed")
            converted = (self.cache / path.with_suffix(".ort").name).resolve(strict=True)
            if converted.parent != self.cache:
                raise ValueError("converted path escapes the cache")
            guard = _ReadGuard(converted)
            size, sha = MODELS[path.name]
            if converted.stat().st_size != size or file_sha256(converted) != sha:
                raise ValueError("converted model changed")
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = THREADS
            opts.inter_op_num_threads = 1
            opts.enable_cpu_mem_arena = False
            opts.log_severity_level = 3
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            opts.add_session_config_entry("session.use_memory_mapped_ort_model", "1")
            opts.add_session_config_entry("session.use_ort_model_bytes_for_initializers", "1")
            native = ort.InferenceSession(str(converted), sess_options=opts, providers=["CPUExecutionProvider"])
            if native.get_providers() != ["CPUExecutionProvider"]:
                raise ValueError("unexpected provider")
            # Verify again while the file remains guarded, then hand the
            # handle off to the lifetime wrapper.
            if file_sha256(converted) != sha:
                raise ValueError("converted model changed during initialization")
            result = _MappedSession(_HeldSession(native, guard), path, threads, self.fallback)
            guard = None
            return result
        except Exception as exc:
            LOG.warning("Indra mapped %s not available; using ONNX: %s", path.name, str(exc))
            # Drop the unqualified session before releasing its guard.
            native = None
            if guard is not None:
                guard.close()
            return self.fallback(path, threads)


def open_qualified(source: Path, threads: int, fallback: Callable) -> QualifiedPack | None:
    """Opt-in only, require a local manifest and byte-for-byte qualified cache."""
    cache_env = os.environ.get("AUTOFIND_INDRA_ORT_PACK_DIR")
    if os.environ.get("AUTOFIND_INDRA_ORT_MMAP", "0") != "1" or not cache_env:
        return None
    try:
        import onnxruntime as ort

        from .indra import INDRA_ARTIFACTS, file_sha256, verify_pack

        if not _host_matches() or threads != THREADS:
            raise ValueError("unqualified hardware or session configuration")
        if ort.__version__ != RUNTIME or ort.get_build_info() != BUILD:
            raise ValueError("unqualified ONNXRuntime version/build")
        if "CPUExecutionProvider" not in ort.get_available_providers():
            raise ValueError("CPU provider unavailable")
        source = source.resolve()
        cache = Path(cache_env).resolve()
        if cache == source or cache.is_relative_to(source):
            raise ValueError("converted cache must be separate from the source pack")
        if problem := verify_pack(source):
            raise ValueError(problem)
        with (cache / "manifest.json").open("rb") as f:
            raw = f.read(65537)
        if len(raw) > 65536:
            raise ValueError("oversized manifest")
        manifest = json.loads(raw)
        fields = qualification_fields(manifest)
        if not fields or any(manifest.get(k) != v for k, v in fields.items()):
            raise ValueError("wrong or unqualified converted manifest")
        artifacts = {a.name: a for a in INDRA_ARTIFACTS}
        for row in manifest["models"]:
            name = row["name"]
            source_info = artifacts[name]
            if row["source_sha"] != source_info.sha256 or row["size"] != source_info.bytes_expected:
                raise ValueError(f"{name}: source manifest mismatch")
            path = cache / Path(name).with_suffix(".ort").name
            size, sha = MODELS[name]
            if (path.resolve().parent != cache or path.stat().st_size != size
                    or file_sha256(path) != sha):
                raise ValueError(f"{name}: converted manifest mismatch")
        return QualifiedPack(source, cache, fallback)
    except Exception as exc:
        LOG.warning("Indra mapped cache not qualified; using ONNX: %s", str(exc))
        return None
