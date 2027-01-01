"""Code payload reuse never shares path-specific symbols or displaces text."""
from __future__ import annotations

from unittest.mock import patch

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_extract import _extract_batch_job, _extract_text_job
from core.scanner import FileEntry


def _entry(path, text, kind="code"):
    path.write_text(text, encoding="utf-8")
    stamp = path.stat()
    return FileEntry(str(path), stamp.st_size, stamp.st_mtime, kind)


def test_exact_code_reuse_recomputes_symbols_for_each_language(tmp_path):
    text = "def python_symbol():\n    return 17\nfunction js_symbol() {}\n"
    paths = [_entry(tmp_path / "a.py", text), _entry(tmp_path / "b.js", text),
             _entry(tmp_path / "c.py", text)]
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    expected = [_extract_text_job(entry, config, embedder=encoder) for entry in paths]
    with patch("core.index_extract._worker_embedder", return_value=encoder), \
            patch.object(encoder, "encode_passages", wraps=encoder.encode_passages) as encode:
        got = _extract_batch_job(list(enumerate(paths)), config)
        assert encode.call_count == 1
    for actual, old in zip(got, expected, strict=True):
        for key in ("digest", "text", "spans", "vector", "packed", "doc_date", "symbols"):
            assert actual[key] == old[key]
    assert got[0]["symbols"] != got[1]["symbols"]
    assert got[0]["symbols"] == got[2]["symbols"]


def test_code_cache_uses_only_spare_text_slots(tmp_path):
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    cache = {}
    for i in range(16):
        entry = _entry(tmp_path / f"code{i}.py", f"def sample_{i}(): return {i}")
        _extract_text_job(entry, config, embedder=encoder, prepared_cache=cache)
    assert len(cache) == 16 and all(len(key) == 33 for key in cache)
    texts = []
    for i in range(16):
        entry = _entry(tmp_path / f"text{i}.txt", f"invoice sample {i}", "text")
        texts.append(entry)
        _extract_text_job(entry, config, embedder=encoder, prepared_cache=cache)
    assert len(cache) == 16 and all(len(key) == 32 for key in cache)
    with patch.object(encoder, "encode_passages", wraps=encoder.encode_passages) as encode:
        _extract_text_job(texts[0], config, embedder=encoder, prepared_cache=cache)
        assert encode.call_count == 0
        old = _entry(tmp_path / "new.py", "def sample_0(): return 0")
        _extract_text_job(old, config, embedder=encoder, prepared_cache=cache)
        assert encode.call_count == 1
    assert len(cache) == 16 and all(len(key) == 32 for key in cache)


def test_cached_code_still_honors_content_skip_and_known_digest(tmp_path):
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    cache = {}
    entry = _entry(tmp_path / "code.py", "def sample(): return 0")
    old = _extract_text_job(entry, config, embedder=encoder, prepared_cache=cache)
    assert "symbols" in old and "symbols" not in next(iter(cache.values()))
    entry.indexed_digest = old["digest"]
    assert _extract_text_job(entry, config, embedder=encoder, prepared_cache=cache)["status"] == "same-content"
    entry.indexed_digest = None
    entry.size = 2 * 1024**2
    config.content_skip_over_mb = 1
    assert _extract_text_job(entry, config, embedder=encoder, prepared_cache=cache)["status"] == "no-text"
