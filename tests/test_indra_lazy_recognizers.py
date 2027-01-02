"""Lazy verified-only graph construction; routing and fallback stay canonical."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from core.ocr import indra


@pytest.fixture
def pack(tmp_path, monkeypatch):
    vocab = {"blank": 0, "chars": ["A", "B"]}
    metadata = json.dumps({"vocab": vocab, "vocab_cjk": vocab, "vocab_rtl": vocab,
                           "vocab_world": vocab, "script_groups": ["base", "cjk", "rtl", "world"]})
    artifacts = []
    for name in indra.PACK_FILES:
        data = metadata.encode("utf-8") if name == "meta.json" else name.encode("ascii")
        (tmp_path / name).write_bytes(data)
        artifacts.append(indra.Artifact(name, len(data), hashlib.sha256(data).hexdigest()))
    monkeypatch.setattr(indra, "INDRA_ARTIFACTS", tuple(artifacts))
    monkeypatch.setenv("AUTOFIND_INDRA_PACK_DIR", str(tmp_path))
    return tmp_path


class Session:
    def __init__(self, path):
        self.name = path.name

    def get_outputs(self):
        return [SimpleNamespace(name="out")]

    def run(self, _names, feed):
        return [self.name]


def test_verified_load_defers_only_recognizers_and_preserves_groups(pack, monkeypatch):
    calls = []
    def new(path, threads):
        calls.append((path.name, threads))
        return Session(path)
    monkeypatch.setattr(indra, "_session", new)
    monkeypatch.setenv("AUTOFIND_LAZY_INDRA_RECOGNIZERS", "1")
    e = indra.Engine.load(pack, 2)
    assert e._lazy_recognizers is not None
    assert [name for name, _ in calls] == ["det.onnx", "script.onnx", "orient.onnx"]
    assert [g.name for g in e.groups] == ["cjk", "rtl", "world"]
    assert indra._run(e.rec, {}) == {"out": "rec.onnx"}
    assert indra._run(e.groups[0].session, {}) == {"out": "rec_cjk.onnx"}
    assert indra._run(e.rec, {}) == {"out": "rec.onnx"}
    assert [name for name, _ in calls] == ["det.onnx", "script.onnx", "orient.onnx", "rec.onnx", "rec_cjk.onnx"]
    assert all(threads == 2 for _, threads in calls)


def test_same_session_is_initialized_once_and_graph_initializations_serialized(pack, monkeypatch):
    calls = []
    active = high = 0
    lock = threading.Lock()
    def new(path, threads):
        nonlocal active, high
        with lock:
            active += 1
            high = max(high, active)
            calls.append(path.name)
        time.sleep(.005)
        with lock:
            active -= 1
        return Session(path)
    monkeypatch.setattr(indra, "_session", new)
    monkeypatch.setenv("AUTOFIND_LAZY_INDRA_RECOGNIZERS", "1")
    e = indra.Engine.load(pack)
    with ThreadPoolExecutor(max_workers=8) as executor:
        fns = [e.rec, *(g.session for g in e.groups)] * 8
        values = list(executor.map(lambda session: indra._run(session, {}), fns))
    assert values == [{"out": n} for n in ("rec.onnx", "rec_cjk.onnx", "rec_rtl.onnx", "rec_world.onnx")] * 8
    assert all(calls.count(name) == 1 for name in indra.PACK_FILES if name != "meta.json")
    assert high == 1


@pytest.mark.parametrize("enabled", ["0", "1"])
def test_failed_preflight_keeps_legacy_failure_of_unused_corrupt_group(pack, monkeypatch, enabled):
    (pack / "rec_world.onnx").write_bytes(b"bad")
    calls = []
    def new(path, _):
        calls.append(path.name)
        if path.name == "rec_world.onnx":
            raise ValueError("unreadable ONNX graph")
        return Session(path)
    monkeypatch.setattr(indra, "_session", new)
    monkeypatch.setenv("AUTOFIND_LAZY_INDRA_RECOGNIZERS", enabled)
    with pytest.raises(ValueError, match="unreadable ONNX graph"):
        indra.Engine.load(pack)
    assert calls == ["rec_cjk.onnx", "rec_rtl.onnx", "rec_world.onnx"]


@pytest.mark.parametrize("failure", ["checksum", "during", "runtime"])
def test_late_failure_disables_entire_engine_and_uses_existing_outer_fallback(
    pack, monkeypatch, failure,
):
    from core import ocr
    calls = []
    def new(path, _):
        calls.append(path.name)
        if path.name == "rec_world.onnx":
            if failure == "runtime":
                raise ValueError("ORT incompatible graph")
            if failure == "during":
                path.write_bytes(b"changed while loading")
        return Session(path)
    monkeypatch.setattr(indra, "_session", new)
    monkeypatch.setenv("AUTOFIND_LAZY_INDRA_RECOGNIZERS", "1")
    e = indra.Engine.load(pack)
    if failure == "checksum":
        (pack / "rec_world.onnx").write_bytes(b"X" * len(b"rec_world.onnx"))
    with pytest.raises(RuntimeError, match="failed to load deferred rec_world"):
        indra._run(e.groups[2].session, {})
    if failure == "checksum":
        assert "rec_world.onnx" not in calls
    else:
        assert calls.count("rec_world.onnx") == 1
    for _ in range(2):
        with pytest.raises(RuntimeError, match="failed to load deferred rec_world"):
            indra._run(e.rec, {})
        with pytest.raises(RuntimeError, match="failed to load deferred rec_world"):
            e.read(np.zeros((1, 1), dtype=np.uint8))
    # No retry or silently mislabeled text: the same outer OCR fallback path
    # sees None as with an eager graph initialization failure.
    monkeypatch.setattr(indra, "_CORE", e)
    assert ocr._run(indra.IndraEngine(), Image.new("RGB", (4, 4), "white"), False) is None
    assert "rec.onnx" not in calls


def test_default_does_not_hash_or_defer(pack, monkeypatch):
    calls = []
    def new(path, _):
        calls.append(path.name)
        return Session(path)
    monkeypatch.setattr(indra, "_session", new)
    monkeypatch.setenv("AUTOFIND_LAZY_INDRA_RECOGNIZERS", "0")
    def no_hash(*_):
        raise AssertionError("legacy load does not verify hashes")
    monkeypatch.setattr(indra, "verify_pack", no_hash)
    e = indra.Engine.load(pack)
    assert e._lazy_recognizers is None
    assert calls == ["rec_cjk.onnx", "rec_rtl.onnx", "rec_world.onnx", "det.onnx",
                     "rec.onnx", "script.onnx", "orient.onnx"]
