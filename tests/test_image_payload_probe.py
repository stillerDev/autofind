"""Image payload validation does not materialize thumbnails or OCR blobs."""
from unittest.mock import patch

from core.embed import HashingEmbedder
from core.store import Store


def insert_image(store, path, digest, *, file_digest=None, own_payload=True):
    stamp = path.stat()
    fid = store.upsert_file(str(path), stamp.st_size, stamp.st_mtime, digest if file_digest is None else file_digest, "image")
    if own_payload:
        store.upsert_image(str(path), fid, digest, 1, 1, stamp.st_size, stamp.st_mtime, b"synthetic thumbnail", "OCR sample", None, None)
    store.commit()
    return fid


def test_owned_payload_uses_narrow_query(tmp_path):
    path = tmp_path / "canonical.jpg"
    path.write_bytes(b"mock image")
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim) as store:
        insert_image(store, path, b"digest")
        with patch.object(store, "get_file", side_effect=AssertionError("unnecessary metadata query")), patch.object(store, "image_by_file_id", side_effect=AssertionError("unnecessary payload query")):
            assert store.image_payload_available(str(path))
            assert not store.image_payload_available(str(tmp_path / "unindexed.jpg"))


def test_missing_or_stale_own_payload_still_checks_live_twin(tmp_path):
    twin = tmp_path / "canonical.jpg"
    twin.write_bytes(b"mock image")
    copy = tmp_path / "copy.jpg"
    copy.write_bytes(twin.read_bytes())
    stale = tmp_path / "stale.jpg"
    stale.write_bytes(twin.read_bytes())
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim) as store:
        insert_image(store, twin, b"target digest")
        insert_image(store, copy, b"target digest", own_payload=False)
        insert_image(store, stale, b"obsolete digest", file_digest=b"target digest")
        assert store.image_payload_available(str(copy))
        assert store.image_payload_available(str(stale))
        twin.write_bytes(b"changed size")
        assert not store.image_payload_available(str(copy))
        assert not store.image_payload_available(str(stale))
        twin.unlink()
        assert not store.image_payload_available(str(copy))


def test_nonunique_legacy_image_file_id_preserves_first_row_check(tmp_path):
    path = tmp_path / "image.jpg"
    path.write_bytes(b"mock image")
    other = tmp_path / "legacy.jpg"
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim) as store:
        fid = insert_image(store, path, b"obsolete", file_digest=b"target")
        # Legacy/inconsistent data can contain two images sharing a file ID.
        # A later stale path must not become a valid canonical twin merely
        # because its digest matches; the filesystem stamp check still applies.
        store.upsert_image(str(other), fid, b"target", 1, 1, 10, 1, None, None, None, None)
        store.commit()
        assert store.image_by_file_id(fid)["sha256"] == b"obsolete"
        assert not store.image_payload_available(str(path))
