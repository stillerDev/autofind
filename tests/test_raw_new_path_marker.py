"""Opt-in raw new-path markers preserve inserts while avoiding repeated normcase."""

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_extract import _extract_text_job
from core.index_persist import store_prepared
from core.index_stats import IndexStats
from core.scanner import FileEntry
from core.store import Store


def _indexed_row(tmp_path, mode):
    config = IndexConfig(home=tmp_path / f"home-{mode}", ocr_enabled=False)
    embedder = HashingEmbedder()
    path = tmp_path / "fresh.txt"
    path.write_text("new searchable text " * 20, encoding="utf-8")
    stamp = path.stat()
    entry = FileEntry(str(path), stamp.st_size, stamp.st_mtime, "text")
    payload = _extract_text_job(entry, config, embedder=embedder)
    payload = payload.payload if hasattr(payload, "payload") else payload
    with Store(config.db_path, embedder.name, embedder.dim) as store:
        store.mark_new(entry.path)
        assert store.is_new(entry.path)
        stats = IndexStats()
        assert store_prepared(entry, payload, store, stats, False) == "index"
        store.commit()
        assert not store.is_new(entry.path)
        row = store.get_file(entry.path)
        keys = ("size", "sha256", "kind", "text_hash", "doc_date")
        postings = [
            tuple(r) for r in store.conn.execute(
                "SELECT rowid, bm25(chunks_fts) FROM chunks_fts WHERE chunks_fts MATCH 'searchable'"
            )
        ]
        return (
            tuple(row[key] for key in keys),
            stats.indexed, stats.chunks, store.file_text(int(row["id"])), postings,
        )


def test_raw_marker_matches_default_prepared_insert(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_RAW_NEW_PATH", "0")
    expected = _indexed_row(tmp_path, "default")
    monkeypatch.setenv("AUTOFIND_RAW_NEW_PATH", "1")
    actual = _indexed_row(tmp_path, "raw")
    assert actual == expected


def test_raw_marker_exact_path_and_case_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_RAW_NEW_PATH", "1")
    embedder = HashingEmbedder()
    with Store(tmp_path / "index.db", embedder.name, embedder.dim) as store:
        path = str(tmp_path / "Dir" / "A.txt")
        store.mark_new(path)
        assert store.is_new(path)
        # A different spelling is never claimed as the marked new path; the
        # caller safely falls back to the database conflict check.
        assert not store.is_new(path.lower())
        store.end_new(path)
        assert not store.is_new(path)
