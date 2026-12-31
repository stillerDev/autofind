"""Verified image digest hints skip only an actual existing image payload."""
from __future__ import annotations

import os
import shutil
from unittest.mock import patch

import pytest
from PIL import Image

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_extract import _extract_image_job
from core.index_persist import PreparedReuseInvalid, store_prepared
from core.index_stats import IndexStats
from core.indexer import run_index
from core.scanner import FileEntry, sha256_file
from core.store import Store


def entry_for(path, digest=None):
    stamp = path.stat()
    return FileEntry(str(path), stamp.st_size, stamp.st_mtime, "image", digest)


def test_exact_image_hint_avoids_decode_and_validates_writer_state(tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    path = root / "image.png"
    Image.new("RGB", (40, 40), "red").save(path)
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    with Store(config.db_path, encoder.name, encoder.dim) as store:
        result = run_index([root], config, store, encoder, workers=1)
        assert (result.indexed, result.failed) == (1, 0)
        old = store.get_file(str(path))
        fid = old["id"]
        old_thumb = store.image_by_file_id(fid)["thumb"]
        store.set_note(fid, "preserve me")
        store.set_pin(fid, True)
        store.commit()
        os.utime(path, (1700000010, 1700000010))
        entry = entry_for(path, old["sha256"])
        with patch("core.index_extract.load_image", side_effect=AssertionError("unexpected decode")):
            prepared = _extract_image_job(entry, config)
        assert prepared["status"] == "same-content"
        assert prepared["digest"] == sha256_file(path)
        stats = IndexStats()
        assert store_prepared(entry, prepared, store, stats) == "same-content"
        store.commit()
        assert stats.skipped == 1
        assert store.get_file(str(path))["id"] == fid
        assert store.image_by_file_id(fid)["thumb"] == old_thumb
        assert store.image_by_file_id(fid)["mtime"] == entry.mtime
        assert fid in store.pinned_ids() and store.notes_for([fid])[fid] == "preserve me"
        # A concurrent replacement invalidates the previously prepared hint.
        with Store(config.db_path, encoder.name, encoder.dim) as other:
            other.upsert_file(str(path), entry.size, entry.mtime, b"other digest", "image")
            other.commit()
        with pytest.raises(PreparedReuseInvalid):
            store_prepared(entry, prepared, store, IndexStats())
        store.commit()
        assert store.get_file(str(path))["sha256"] == b"other digest"


def test_changed_and_name_only_duplicate_hints_keep_existing_behavior(tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    original = root / "original.png"
    duplicate = root / "duplicate.png"
    Image.new("RGB", (40, 40), "red").save(original)
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    with Store(config.db_path, encoder.name, encoder.dim) as store:
        run_index([root], config, store, encoder, workers=1)
        old_digest = store.get_file(str(original))["sha256"]
        shutil.copy2(original, duplicate)
        entry = entry_for(duplicate, old_digest)
        from core.index_extract import load_image
        with patch("core.index_extract.load_image", wraps=load_image) as decode:
            prepared = _extract_image_job(entry, config)
        assert prepared["status"] == "seen-image"
        assert decode.call_count == 1
        # A changed digest is read exactly once, but still decodes/reindexes.
        Image.new("RGB", (40, 40), "blue").save(original)
        entry = entry_for(original, old_digest)
        with (patch("core.index_extract.sha256_file", wraps=sha256_file) as hash_file,
              patch("core.index_extract._worker_visual", return_value=None)):
            changed = _extract_image_job(entry, config)
        assert changed.get("status") != "same-content"
        assert changed["thumb"] and changed["digest"] != old_digest
        assert hash_file.call_count == 1


def test_parallel_opt_in_omits_touched_decode_without_changing_payload(tmp_path, monkeypatch):
    root = tmp_path / "corpus"
    root.mkdir()
    for i in range(24):
        Image.new("RGB", (40, 40), (i, 80, 90)).save(root / f"{i:02}.png")
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    monkeypatch.setenv("AUTOFIND_NO_THREADS", "1")
    monkeypatch.setenv("AUTOFIND_THREAD_POOL", "0")
    monkeypatch.setenv("AUTOFIND_IMAGE_DIGEST_HINT", "0")
    with Store(config.db_path, encoder.name, encoder.dim) as store:
        fresh = run_index([root], config, store, encoder, workers=2)
        assert (fresh.indexed, fresh.failed) == (24, 0)
        query = "SELECT id,path,file_id,sha256,thumb,width,height,phash FROM images ORDER BY path"
        before = list(map(tuple, store.conn.execute(query)))
        for path in root.iterdir():
            os.utime(path, (1700000010, 1700000010))
        baseline = run_index([root], config, store, encoder, workers=2)
        assert (baseline.skipped, baseline.indexed, baseline.failed) == (24, 0, 0)
        assert "decode" in baseline.timings
        monkeypatch.setenv("AUTOFIND_IMAGE_DIGEST_HINT", "1")
        for path in root.iterdir():
            os.utime(path, (1700000020, 1700000020))
        changed = run_index([root], config, store, encoder, workers=2)
        assert (changed.skipped, changed.indexed, changed.failed) == (24, 0, 0)
        assert "decode" not in changed.timings
        assert list(map(tuple, store.conn.execute(query))) == before


def test_opt_in_leaves_sequential_and_forced_image_decode_unchanged(tmp_path, monkeypatch):
    from core import indexer

    root = tmp_path / "corpus"
    root.mkdir()
    path = root / "image.png"
    Image.new("RGB", (40, 40), "red").save(path)
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    encoder = HashingEmbedder()
    monkeypatch.setenv("AUTOFIND_IMAGE_DIGEST_HINT", "1")
    with Store(config.db_path, encoder.name, encoder.dim) as store:
        run_index([root], config, store, encoder, workers=1)
        os.utime(path, (1700000010, 1700000010))
        with patch("core.indexer.load_image", wraps=indexer.load_image) as decode:
            touched = run_index([root], config, store, encoder, workers=1)
            assert (touched.indexed, touched.failed) == (1, 0)
            assert decode.call_count == 1
            indexer.index_single(store, encoder, path, config)
            assert decode.call_count == 2
