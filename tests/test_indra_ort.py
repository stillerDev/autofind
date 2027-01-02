"""Qualification, immutable mapped weights, and ordinary ONNX fallback."""
from __future__ import annotations

import hashlib
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from core.ocr import indra, indra_ort


class Options:
    def __init__(self):
        self.keys = {}
    def add_session_config_entry(self, k, v):
        self.keys[k] = v


class Session:
    def __init__(self, fail=False):
        self.fail = fail
    def get_providers(self):
        return ["CPUExecutionProvider"]
    def get_outputs(self):
        return ["out"]
    def run(self, _names, feed):
        if self.fail:
            raise RuntimeError("unsupported runtime input")
        return feed


@pytest.fixture
def artifacts(tmp_path, monkeypatch):
    source, cache = tmp_path/"source", tmp_path/"cache"
    source.mkdir()
    cache.mkdir()
    inp = b"pinned ONNX"
    out = b"qualified ORT"
    source_path = source/"rec.onnx"
    mapped_path = cache/"rec.ort"
    source_path.write_bytes(inp)
    mapped_path.write_bytes(out)
    src = indra.Artifact("rec.onnx", len(inp), hashlib.sha256(inp).hexdigest())
    sha = hashlib.sha256(out).hexdigest()
    monkeypatch.setattr(indra, "INDRA_ARTIFACTS", (src,))
    monkeypatch.setattr(indra_ort, "MODELS", {"rec.onnx": (len(out), sha)})
    monkeypatch.setattr(indra_ort, "_host_matches", lambda: True)
    manifest = {"runtime": indra_ort.RUNTIME, "build": indra_ort.BUILD,
                "models": [{"name": "rec.onnx", "source_sha": src.sha256, "size": len(inp),
                            "ort_sha": sha, "ort_size": len(out)}]}
    manifest.update(indra_ort.qualification_fields(manifest))
    (cache/"manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    calls = []
    ordinary_calls = []
    guards = []
    config = {"fail_load": False, "fail_run": False}

    def session(path, sess_options, providers):
        calls.append((path, sess_options, providers))
        if config["fail_load"]:
            raise RuntimeError("incompatible mapped graph")
        return Session(config["fail_run"])

    fake = SimpleNamespace(
        __version__=indra_ort.RUNTIME, get_build_info=lambda: indra_ort.BUILD,
        get_available_providers=lambda: ["CPUExecutionProvider"],
        GraphOptimizationLevel=SimpleNamespace(ORT_ENABLE_ALL=99),
        SessionOptions=Options, InferenceSession=session,
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    class Guard:
        def __init__(self, path):
            self.path = path
            self.closed = False
            guards.append(self)
        def close(self):
            self.closed = True
    monkeypatch.setattr(indra_ort, "_ReadGuard", Guard)
    lock = threading.Lock()
    def ordinary(path, threads):
        with lock:
            ordinary_calls.append((path, threads))
        return Session()
    monkeypatch.setenv("AUTOFIND_INDRA_ORT_MMAP", "1")
    monkeypatch.setenv("AUTOFIND_INDRA_ORT_PACK_DIR", str(cache))
    return SimpleNamespace(source=source, source_path=source_path, cache=cache,
                           mapped_path=mapped_path, manifest=manifest, fake=fake,
                           calls=calls, guards=guards, config=config, ordinary=ordinary,
                           ordinary_calls=ordinary_calls)


def test_qualified_config_and_mapped_lifetime(artifacts):
    a = artifacts
    pack = indra_ort.open_qualified(a.source, 4, a.ordinary)
    assert pack is not None
    wrapped = pack.session(a.source_path, 4)
    assert wrapped.run(None, {"x": 1}) == {"x": 1}
    path, opts, providers = a.calls[0]
    assert path == str(a.mapped_path)
    assert opts.keys == {"session.use_memory_mapped_ort_model": "1",
                         "session.use_ort_model_bytes_for_initializers": "1"}
    assert opts.intra_op_num_threads == 4 and opts.inter_op_num_threads == 1
    assert opts.enable_cpu_mem_arena is False and opts.graph_optimization_level == 99
    assert providers == ["CPUExecutionProvider"] and not a.ordinary_calls
    assert not a.guards[0].closed
    del wrapped
    assert a.guards[0].closed


@pytest.mark.parametrize("bad", ["flag", "runtime", "build", "source", "ort", "manifest",
                                "qualification", "threads", "config", "missing"])
def test_unqualified_pack_never_constructs_ort(artifacts, monkeypatch, bad):
    a = artifacts
    nthreads = 4
    if bad == "flag":
        monkeypatch.setenv("AUTOFIND_INDRA_ORT_MMAP", "0")
    elif bad == "runtime":
        a.fake.__version__ = "other"
    elif bad == "build":
        a.fake.get_build_info = lambda: "other"
    elif bad == "source":
        a.source_path.write_bytes(b"modified source")
    elif bad == "ort":
        a.mapped_path.write_bytes(b"modified ORT")
    elif bad == "threads":
        nthreads = 2
    elif bad == "missing":
        a.mapped_path.unlink()
    else:
        if bad == "manifest":
            a.manifest["models"][0]["source_sha"] = "wrong"
        elif bad == "qualification":
            a.manifest["qualification"] = "wrong"
        else:
            a.manifest["config"] = {"provider": "wrong"}
        (a.cache/"manifest.json").write_text(json.dumps(a.manifest), encoding="utf-8")
    assert indra_ort.open_qualified(a.source, nthreads, a.ordinary) is None
    assert not a.calls and not a.guards


@pytest.mark.parametrize("bad", ["modified", "constructor", "runtime"])
def test_load_or_run_failure_uses_canonical_session_once(artifacts, bad):
    a = artifacts
    pack = indra_ort.open_qualified(a.source, 4, a.ordinary)
    assert pack is not None
    if bad == "modified":
        a.mapped_path.write_bytes(b"bad")
    if bad == "constructor":
        a.config["fail_load"] = True
    if bad == "runtime":
        a.config["fail_run"] = True
    session = pack.session(a.source_path, 4)
    with ThreadPoolExecutor(max_workers=8) as executor:
        assert list(executor.map(lambda i: session.run(None, i), range(30))) == list(range(30))
    assert a.ordinary_calls == [(a.source_path, 4)]
    assert a.guards and all(g.closed for g in a.guards)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows map guard")
def test_guard_prevents_accidental_cache_rewrite(tmp_path):
    p = tmp_path/"synthetic-model.ort"
    p.write_bytes(b"old")
    guard = indra_ort._ReadGuard(p)
    try:
        assert p.read_bytes() == b"old"
        with pytest.raises(OSError):
            p.write_bytes(b"new")
        with pytest.raises(OSError):
            p.unlink()
    finally:
        guard.close()
    p.write_bytes(b"new")
    assert p.read_bytes() == b"new"
