import sys
from types import SimpleNamespace

import pytest

from core.embed import onnx_e5


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("provider, fails", [("CPUExecutionProvider", False), ("CUDAExecutionProvider", False), ("CUDAExecutionProvider", True), ("DmlExecutionProvider", True)])
def test_e5_memory_arena_policy_only_applies_to_cpu_sessions(tmp_path, monkeypatch, enabled, provider, fails):
    (tmp_path / "model.onnx").write_bytes(b"mock")
    (tmp_path / "tokenizer.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("AUTOFIND_DISABLE_E5_CPU_ARENA", "1" if enabled else "0")
    providers = [provider] if provider == "CPUExecutionProvider" else [provider, "CPUExecutionProvider"]
    monkeypatch.setattr(onnx_e5, "session_providers", lambda: providers)
    observed = []

    class SessionOptions:
        enable_cpu_mem_arena = True

    def session(path, options, providers):
        observed.append((tuple(providers), options.enable_cpu_mem_arena))
        if providers[0] != "CPUExecutionProvider" and fails:
            raise RuntimeError("GPU unavailable")
        return SimpleNamespace(get_inputs=list)

    tokenizer = SimpleNamespace(enable_truncation=lambda **kwargs: None, enable_padding=lambda: None)
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(SessionOptions=SessionOptions, InferenceSession=session))
    monkeypatch.setitem(sys.modules, "tokenizers", SimpleNamespace(Tokenizer=SimpleNamespace(from_file=lambda _: tokenizer)))
    embedder = onnx_e5.OnnxE5(tmp_path)
    if provider == "CPUExecutionProvider":
        assert observed == [(tuple(providers), not enabled)]
    elif fails:
        assert observed == [(tuple(providers), True), (("CPUExecutionProvider",), not enabled)]
        assert embedder.provider == "CPUExecutionProvider"
    else:
        assert observed == [(tuple(providers), True)]
        assert embedder.provider == provider
