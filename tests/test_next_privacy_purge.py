import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import pytest

from core import api, nameindex, privacy, store, vault
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.search import scoped_file_ids

TOKEN = "secretpurgeuniqueterm2037"
PATH_MARKER = "UNIQUEPATH2037"
OCR_MARKER = "uniqueocrpurge2037"


def seed(db, tmp_path):
    e = HashingEmbedder()
    writer = store.Store(db, e.name, e.dim, ram_bm25=True)
    path = str(tmp_path / ".ssh" / f"audit-id_rsa-{PATH_MARKER}")
    private = writer.upsert_file(path, 100, 123, "synthetic1", "text")
    writer.replace_chunks(private, TOKEN + " " * 30)
    writer.conn.execute(
        "INSERT INTO images(path,file_id,ocr_text,thumb,ocr_boxes) VALUES (?,?,?,?,?)",
        (path, private, OCR_MARKER, b"syntheticthumb", OCR_MARKER),
    )
    public = writer.upsert_file(str(tmp_path / "public.txt"), 100, 123, "synthetic2", "text")
    writer.replace_chunks(public, "public ordinary content")
    writer.commit()
    return writer, private, public, e


def warm(db, e, tmp_path):
    reader = store.Store(db, e.name, e.dim, readonly=True, ram_bm25=True)
    try:
        scoped_file_ids(reader, [str(tmp_path)])
        nameindex.NAME_CACHE.clear()
        with patch.object(store, "INRAM_BM25_MIN_CHUNKS", 0):
            reader.inram_bm25(wait=0)
            for _ in range(200):
                if reader.inram_bm25(wait=0) is not None:
                    break
                time.sleep(0.025)
            else:
                raise AssertionError("BM25 not built")
    finally:
        reader.close()
    assert list(tmp_path.glob("index.db.nameidx*.bin"))
    assert list(tmp_path.glob("index.db.bm25*.meta.npz"))
    # Old vector formats, abandoned temporary builds and sealed cache from an
    # older mode are derived artifacts, even when not current.
    for suffix in (".vec", ".v1.vec", ".v1.hot", ".v1.vec.123.tmp", ".bm25seal.tmp123"):
        Path(str(db) + suffix).write_bytes(b"synthetic derived payload")
    Path(str(db) + ".backup.zip").write_bytes(b"leave backup alone")


def check_removed(writer, private, public):
    assert writer.file_by_id(private) is None
    assert writer.file_by_id(public) is not None
    assert (
        writer.conn.execute("SELECT COUNT(*) FROM images WHERE file_id=?", (private,)).fetchone()[0]
        == 0
    )
    assert writer.conn.execute("SELECT COUNT(*) FROM file_texts").fetchone()[0] == 1
    assert not [
        p
        for p in writer.path.parent.glob(writer.path.name + "*")
        if privacy._PURGE_SIDECAR.fullmatch(p.name[len(writer.path.name) :])
    ]
    assert Path(str(writer.path) + ".backup.zip").exists()
    raw = writer.path.read_bytes()
    assert all(mark.encode() not in raw for mark in (TOKEN, PATH_MARKER, OCR_MARKER))


def test_direct_purge_removes_stale_artifacts_and_preserves_public(tmp_path):
    db = tmp_path / "index.db"
    w, private, public, e = seed(db, tmp_path)
    try:
        warm(db, e, tmp_path)
        result = privacy.purge_indexed(w)
        assert result["removed"] == 1
        check_removed(w, private, public)
    finally:
        store.clear_bm25_cache()
        nameindex.NAME_CACHE.clear()
        w.close()


def test_locked_sidecar_fails_before_deleting_rows(tmp_path):
    db = tmp_path / "index.db"
    w, private, public, e = seed(db, tmp_path)
    try:
        warm(db, e, tmp_path)
        target = next(tmp_path.glob("index.db.nameidx*.bin"))
        orig = Path.unlink

        def fail(self, *args, **kwargs):
            if self == target:
                raise PermissionError("synthetic external mapping")
            return orig(self, *args, **kwargs)

        with patch.object(Path, "unlink", fail):
            with pytest.raises(PermissionError, match="synthetic external mapping"):
                privacy.purge_indexed(w)
        assert w.file_by_id(private) is not None
        assert w.file_by_id(public) is not None
        assert target.exists()
        w.conn.rollback()
        assert privacy.purge_indexed(w)["removed"] == 1
        check_removed(w, private, public)
    finally:
        store.clear_bm25_cache()
        nameindex.NAME_CACHE.clear()
        w.close()


def test_http_purge_actual_artifacts_and_exclusive_guard(tmp_path):
    db = tmp_path / "index.db"
    w, private, public, e = seed(db, tmp_path)
    warm(db, e, tmp_path)
    w.close()
    config = IndexConfig(home=tmp_path / "home")
    config.ensure_home()
    server, base = api.start_server(db, config, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(method, path, payload=None):
        body = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(
            base + path, data=body, headers={"Content-Type": "application/json"}, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as res:
                return res.status, json.loads(res.read())
        except urllib.error.HTTPError as ex:
            return ex.code, json.loads(ex.read())

    try:
        with api._index_access() as allowed:
            assert allowed
            status, _ = request("POST", "api/privacy/purge", {})
            assert status == 409
        # Purge must also refuse a running seal while the seal route itself
        # retains the existing HTTP 409 progress-response contract.
        with patch.dict(api._SEAL, {"working": True, "action": "on"}):
            status, _ = request("POST", "api/privacy/purge", {})
            assert status == 409
        status, result = request("POST", "api/privacy/purge", {})
        assert status == 200, result
        assert result["removed"] == 1
        with store.Store(db, e.name, e.dim, readonly=True) as reader:
            check_removed(reader, private, public)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        api.evict_caches("privacy purge")
        store.clear_bm25_cache()
        nameindex.NAME_CACHE.clear()
        vault.install(None)
