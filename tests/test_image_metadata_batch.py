"""Image metadata batches carry exact own-payload evidence without changing aliases."""
from __future__ import annotations

import shutil
import sqlite3
from unittest.mock import patch

from PIL import Image

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import run_index
from core.store import Store


def test_image_metadata_batch_preserves_order_and_default_columns(tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    photo = root / "image.png"
    doc = root / "notes.txt"
    Image.new("RGB", (40, 40), "red").save(photo)
    doc.write_text("sample searchable document " * 20, encoding="utf-8")
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    embedder = HashingEmbedder()
    with Store(config.db_path, embedder.name, embedder.dim) as store:
        run_index([root], config, store, embedder, workers=1)
        wanted = [str(doc), str(photo), str(root / "missing.png"), str(photo)]
        ordinary = store.file_stats_batch(wanted)
        batch = store.file_stats_batch(wanted, include_image_payload=True)
        assert len(batch) == len(wanted)
        assert ordinary[0].keys() == ["size", "mtime", "sha256"]
        assert [tuple(row) for row in ordinary] == [tuple(row)[:3] for row in batch]
        assert [row["own_image_payload"] for row in batch] == [0, 1, 0, 1]
        # Even old/manual duplicate file_id rows must not multiply a batch.
        fid = store.get_file(str(photo))["id"]
        store.conn.execute("INSERT INTO images(path,file_id,sha256) VALUES(?,?,?)",
                           (str(root / "legacy.png"), fid, b"other digest"))
        assert len(store.file_stats_batch(wanted, include_image_payload=True)) == len(wanted)
        store.conn.execute("UPDATE images SET sha256=? WHERE file_id=?", (b"wrong", fid))
        assert not store.file_stats_batch([str(photo)], include_image_payload=True)[0]["own_image_payload"]


def test_unchanged_canonical_image_uses_batch_alias_still_uses_fallback(tmp_path):
    history = tmp_path / "history"
    incoming = tmp_path / "incoming"
    history.mkdir()
    incoming.mkdir()
    photo = history / "image.png"
    alias = incoming / "alias.png"
    Image.new("RGB", (40, 40), "red").save(photo)
    shutil.copy2(photo, alias)
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    embedder = HashingEmbedder()
    with Store(config.db_path, embedder.name, embedder.dim) as store:
        run_index([history], config, store, embedder, workers=1)
        run_index([incoming], config, store, embedder, workers=1)
        canonical = store.get_file(str(photo))["id"]
        before = store.image_by_file_id(canonical)["thumb"]
        with patch.object(store, "image_payload_available", wraps=store.image_payload_available) as fallback:
            stats = run_index([history, incoming], config, store, embedder, workers=1)
        assert (stats.skipped, stats.failed, stats.indexed) == (2, 0, 0)
        assert [c.args[0] for c in fallback.call_args_list] == [str(alias)]
        assert store.image_by_file_id(canonical)["thumb"] == before
        # SQL batch failure retains the original per-path validation path.
        with (patch.object(store, "file_stats_batch", side_effect=sqlite3.OperationalError("synthetic")),
              patch.object(store, "image_payload_available", wraps=store.image_payload_available) as fallback):
            stats = run_index([history, incoming], config, store, embedder, workers=1)
        assert (stats.skipped, stats.failed) == (2, 0)
        assert {c.args[0] for c in fallback.call_args_list} == {str(photo), str(alias)}
        # Missing/mismatched own image data must not get a metadata-only skip.
        store.conn.execute("UPDATE images SET sha256=? WHERE file_id=?", (b"wrong", canonical))
        store.commit()
        stats = run_index([history], config, store, embedder, workers=1)
        assert (stats.indexed, stats.failed) == (1, 0)
        assert store.image_by_file_id(canonical)["sha256"] == store.get_file(str(photo))["sha256"]
