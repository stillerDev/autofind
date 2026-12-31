"""Large deterministic hashing jobs consume chunk slices without a list copy."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from core.config import IndexConfig
from core.embed.hashing import HashingEmbedder
from core.index_extract import _extract_text_job
from core.scanner import FileEntry


class ListEncoder(HashingEmbedder):
    def encode_passages(self, texts):
        assert isinstance(texts, list)
        return super().encode_passages(texts)


@pytest.mark.parametrize("native", ["0", "1"])
def test_large_unicode_stream_matches_existing_list_bytes(tmp_path, monkeypatch, native):
    monkeypatch.setenv("AUTOFIND_NATIVE_HASHING", native)
    path = tmp_path / "document.txt"
    text = " \r\n" + "Invoice 2025-03-01 Привет 中😀 words.\r\n" * 2200 + " \n"
    path.write_bytes(text.encode("utf-8"))
    stat = path.stat()
    entry = FileEntry(str(path), stat.st_size, stat.st_mtime, "text")
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    expected = _extract_text_job(entry, config, embedder=ListEncoder())
    with patch("core.index_extract.chunk_text", side_effect=AssertionError("eager chunk list")):
        result = _extract_text_job(entry, config, embedder=HashingEmbedder())
    for key in ("text", "digest", "spans", "packed", "vector", "doc_date"):
        assert result[key] == expected[key]
    assert result["doc_date"] == "2025-03-01"


def test_small_hashing_job_retains_list_input(tmp_path):
    path = tmp_path / "small.txt"
    path.write_text("sample file text", encoding="utf-8")
    stat = path.stat()
    entry = FileEntry(str(path), stat.st_size, stat.st_mtime, "text")
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    with patch.object(encoder, "encode_passages", wraps=encoder.encode_passages) as encode:
        result = _extract_text_job(entry, config, embedder=encoder)
        assert isinstance(encode.call_args.args[0], list)
    assert result["text"] == "sample file text"
