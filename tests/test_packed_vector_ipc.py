"""Worker-packed sign bits preserve exact persisted vectors and file identity."""
from __future__ import annotations

import os
import pickle
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from core import filevec
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_extract import _extract_batch_job
from core.indexer import run_index
from core.store import Store


def test_vector_payload_roundtrip_and_image_guard(monkeypatch):
    row = np.array([0, -0.0, 1, -1, 0.001, -0.001, np.inf, -np.inf, np.nan], np.float32)
    payload = {"text": "sample", "vector": row.tobytes()}
    jobs = [(1, SimpleNamespace(kind="text"))]
    with patch("core.index_extract._extract_text_job", return_value=payload):
        monkeypatch.setenv("AUTOFIND_PACKED_VECTOR_IPC", "0")
        baseline = _extract_batch_job(jobs, IndexConfig())[0]
        monkeypatch.setenv("AUTOFIND_PACKED_VECTOR_IPC", "1")
        packed = _extract_batch_job(jobs, IndexConfig())[0]
    assert baseline["vector"] == row.tobytes()
    assert "vector" not in packed
    assert packed["vector_bits"] == (len(row), filevec.to_bits(row))
    assert payload["vector"] == row.tobytes()
    big = {"text": "sample", "vector": np.tile(row, 43).tobytes()}
    with patch("core.index_extract._extract_text_job", return_value=big):
        candidate = _extract_batch_job(jobs, IndexConfig())[0]
    assert len(pickle.dumps(candidate)) < len(pickle.dumps(big)) // 3
    with patch("core.index_extract._extract_image_job", return_value=big):
        image = _extract_batch_job([(1, SimpleNamespace(kind="image"))], IndexConfig())[0]
    assert image["vector"] == big["vector"] and "vector_bits" not in image
    for vector in (None, b"", b"bad"):
        with patch("core.index_extract._extract_text_job", return_value={"vector": vector}):
            assert _extract_batch_job(jobs, IndexConfig())[0]["vector"] == vector


def test_parallel_packed_vectors_preserve_search_and_ids(tmp_path, monkeypatch):
    root = tmp_path / "corpus"
    root.mkdir()
    for i in range(1200):
        (root / f"{i:04}.txt").write_text(f"invoice sample unique searchable document {i:04}", encoding="utf-8")
    (root / "large.txt").write_text("invoice sample phrase \u0410\u0411\u0412 " * 4000, encoding="utf-8")
    monkeypatch.setenv("AUTOFIND_NO_THREADS", "1")
    monkeypatch.setenv("AUTOFIND_THREAD_POOL", "0")
    monkeypatch.setenv("AUTOFIND_PACKED_TEXT_IPC", "1")
    snapshots = []
    for mode in ("0", "1"):
        monkeypatch.setenv("AUTOFIND_PACKED_VECTOR_IPC", mode)
        config = IndexConfig(home=tmp_path / f"home-{mode}", ocr_enabled=False, privacy=False)
        embedding = HashingEmbedder()
        for path in root.iterdir():
            if path.name != "large.txt":
                path.write_text(f"invoice sample unique searchable document {path.stem}", encoding="utf-8")
            os.utime(path, (1700000000, 1700000000))
        with Store(config.db_path, embedding.name, embedding.dim, ram_bm25=False) as store:
            result = run_index([root], config, store, embedding, workers=2)
            assert (result.indexed, result.failed) == (1201, 0)
            identity = {r["path"]: r["id"] for r in store.conn.execute("SELECT id,path FROM files")}
            target = str(root / "0000.txt")
            store.set_note(identity[target], "preserve me")
            store.set_pin(identity[target], True)
            store.commit()
            (root / "0000.txt").write_text("changed invoice sample unique searchable document 0000", encoding="utf-8")
            os.utime(root / "0000.txt", (1700000010, 1700000010))
            changed = run_index([root], config, store, embedding, workers=2)
            assert (changed.indexed, changed.failed) == (1, 0)
            assert {r["path"]: r["id"] for r in store.conn.execute("SELECT id,path FROM files")} == identity
            assert store.notes_for([identity[target]]) == {identity[target]: "preserve me"}
            assert identity[target] in store.pinned_ids()
            queries = [
                "SELECT path,size,mtime,sha256,kind,text_hash,doc_date FROM files ORDER BY path",
                "SELECT f.path,c.ord,c.start,c.len FROM chunks c JOIN files f ON f.id=c.file_id ORDER BY f.path,c.ord",
                "SELECT f.path,v.dim,v.bits FROM file_vectors v JOIN files f ON f.id=v.file_id ORDER BY f.path",
                "SELECT hash,raw_len,block_size,offsets,data FROM file_texts ORDER BY hash",
                "SELECT f.path,c.ord,bm25(chunks_fts) FROM chunks_fts JOIN chunks c ON c.id=chunks_fts.rowid JOIN files f ON f.id=c.file_id WHERE chunks_fts MATCH 'invoice' ORDER BY f.path,c.ord",
            ]
            snapshots.append([list(map(tuple, store.conn.execute(query))) for query in queries])
            assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert snapshots[0] == snapshots[1]


def test_invalid_vector_bits_fail_before_mutation(tmp_path):
    embedding = HashingEmbedder()
    with Store(tmp_path / "index.db", embedding.name, embedding.dim) as store:
        fid = store.upsert_file(str(tmp_path / "notes.txt"), 8, 1.0, b"x", "text")
        store.replace_chunks(fid, "original", [(0, 8)], np.ones(384, np.float32))
        store.commit()
        before = store.conn.total_changes
        for malformed in ((384, b"too short"), (0, b""), (-1, b""), (True, b"x")):
            with pytest.raises(ValueError):
                store.replace_chunks(fid, "changed", [(0, 7)], prepared_vector_bits=malformed)
        assert store.conn.total_changes == before
        assert store.file_text(fid) == "original"
