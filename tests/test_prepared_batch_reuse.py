"""Prepared reuse is scoped to deterministic plain-text extraction batches."""
from unittest.mock import patch

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_extract import _extract_batch_job, _extract_text_job
from core.indexer import run_index
from core.scanner import FileEntry
from core.store import Store


def entry(path, text, kind="text"):
    path.write_text(text, encoding="utf-8")
    stamp = path.stat()
    return FileEntry(str(path), stamp.st_size, stamp.st_mtime, kind)


def test_exact_duplicate_batch_reuses_embedding_but_reads_every_path(tmp_path):
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    e = HashingEmbedder()
    a = entry(tmp_path / "a.txt", "invoice 2026-03-17 text unique token " * 100)
    b = entry(tmp_path / "b.txt", "invoice 2026-03-17 text unique token " * 100)
    c = entry(tmp_path / "c.txt", "different invoice content " * 100)
    with patch("core.index_extract._worker_embedder", return_value=e), patch.object(e, "encode_passages", wraps=e.encode_passages) as encode:
        got = _extract_batch_job([(1, a), (2, b), (3, c)], config)
        assert encode.call_count == 2
        assert got[0]["digest"] == got[1]["digest"] != got[2]["digest"]
        for key in ("text", "spans", "packed", "vector", "doc_date"):
            assert got[0][key] == got[1][key]
        # A later batch cannot trust stale prepared content after a change.
        b = entry(tmp_path / "b.txt", "new source content " * 100)
        again = _extract_batch_job([(1, b)], config)
        assert again[0]["digest"] != got[0]["digest"]
        assert encode.call_count == 3


def test_cache_never_bypasses_known_digest_content_policy_or_code(tmp_path):
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    e = HashingEmbedder()
    text = "def task():\n    return 'token sample'\n"
    a = entry(tmp_path / "a.txt", text)
    b = entry(tmp_path / "b.txt", text)
    code = entry(tmp_path / "b.py", text, "code")
    cache = {}
    with patch.object(e, "encode_passages", wraps=e.encode_passages) as encode:
        first = _extract_text_job(a, config, embedder=e, prepared_cache=cache)
        b.indexed_digest = first["digest"]
        assert _extract_text_job(b, config, embedder=e, prepared_cache=cache)["status"] == "same-content"
        code_result = _extract_text_job(code, config, embedder=e, prepared_cache=cache)
        assert code_result["symbols"] and encode.call_count == 2
        b.indexed_digest = None
        b.size = 2 * 1024**2
        config.content_skip_over_mb = 1
        assert _extract_text_job(b, config, embedder=e, prepared_cache=cache)["status"] == "no-text"
        assert encode.call_count == 2


def test_sequential_batch_duplicate_rows_keep_independent_identity(tmp_path):
    root = tmp_path / "tree"
    root.mkdir()
    a = entry(root / "a.txt", "duplicate searchable invoice " * 100)
    b = entry(root / "b.txt", "duplicate searchable invoice " * 100)
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    e = HashingEmbedder()
    with Store(config.db_path, e.name, e.dim) as store:
        with patch.object(e, "encode_passages", wraps=e.encode_passages) as encode:
            stats = run_index([root], config, store, e, workers=1)
            assert stats.indexed == 2 and not stats.failed and encode.call_count == 1
        a_id = store.get_file(a.path)["id"]
        b_id = store.get_file(b.path)["id"]
        assert a_id != b_id
        assert store.file_text(a_id) == store.file_text(b_id)
        assert store.get_file(a.path)["text_hash"] == store.get_file(b.path)["text_hash"]
        store.set_note(b_id, "independent note")
        store.set_pin(b_id, True)
        store.commit()
        entry(root / "b.txt", "changed searchable invoice " * 100)
        stats = run_index([root], config, store, e, workers=1)
        assert stats.indexed == stats.skipped == 1 and not stats.failed
        assert store.get_file(a.path)["id"] == a_id and store.get_file(b.path)["id"] == b_id
        assert store.notes_for([b_id]) == {b_id: "independent note"} and b_id in store.pinned_ids()
        assert "changed" in store.file_text(b_id) and "changed" not in store.file_text(a_id)


def test_cache_is_bounded_and_does_not_reuse_unknown_embedder(tmp_path):
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    e = HashingEmbedder()
    cache = {}
    for i in range(24):
        item = entry(tmp_path / f"{i}.txt", f"unique sample {i:03} term data")
        _extract_text_job(item, config, embedder=e, prepared_cache=cache)
    assert len(cache) == 16

    class CustomEmbedder(HashingEmbedder):
        pass

    custom = CustomEmbedder()
    duplicate = entry(tmp_path / "duplicate.txt", "unique sample 000 term data")
    with patch.object(custom, "encode_passages", wraps=custom.encode_passages) as encode:
        _extract_text_job(duplicate, config, embedder=custom, prepared_cache=cache)
        assert encode.call_count == 1
