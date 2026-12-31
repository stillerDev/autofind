import hashlib
import io
import json
import os
import threading
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest
from PIL import Image

from core import api, image_service, vault
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


def add(store, path, kind):
    stamp = path.stat()
    return store.upsert_file(
        str(path), stamp.st_size, stamp.st_mtime, hashlib.sha256(path.read_bytes()).digest(), kind
    )


def test_real_http_preview_images_and_indexed_contents(tmp_path):
    cfg = IndexConfig(home=tmp_path / "home")
    cfg.ensure_home()
    e = HashingEmbedder()
    p = tmp_path / "alpha.png"
    expected = Image.new("RGBA", (48, 32), (21, 100, 230, 64))
    expected.putpixel((3, 10), (200, 150, 100, 255))
    expected.save(p)
    malformed = tmp_path / "broken.png"
    malformed.write_bytes(b"not an image")
    secret = tmp_path / "passwords" / "a.png"
    secret.parent.mkdir()
    expected.save(secret)
    code = tmp_path / "sample.py"
    code.write_text('print("hello world")', encoding="utf8")
    doc = tmp_path / "sample.pdf"
    doc.write_bytes(b"%PDF synthetic index")
    with Store(cfg.db_path, e.name, e.dim) as s:
        f = add(s, p, "image")
        broken = add(s, malformed, "image")
        hidden = add(s, secret, "image")
        c = add(s, code, "code")
        d = add(s, doc, "pdf")
        s.replace_chunks(d, "PDF indexed text content")
    server, base = api.start_server(cfg.db_path, cfg, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(path):
        try:
            with urlopen(base + path, timeout=10) as r:
                return r.status, r.headers.get("Content-Type"), r.read()
        except HTTPError as r:
            return r.code, r.headers.get("Content-Type"), r.read()

    try:
        for suffix in ("", "&preview=1", "&native=1"):
            status, mime, body = request(f"api/thumb?id={f}{suffix}")
            assert (status, mime) == (200, "image/png")
            assert Image.open(io.BytesIO(body)).tobytes() == expected.tobytes()
        info = json.loads(request(f"api/preview?id={f}")[2])
        assert info["image"]["thumb"].startswith("/api/thumb?id=")
        assert request(f"api/thumb?id={broken}")[0] == 404
        assert request(f"api/thumb?id={hidden}")[0] == 404
        assert json.loads(request(f"api/preview?id={hidden}")[2])["preview_reason"] == "privacy"
        assert json.loads(request(f"api/preview?id={c}")[2])["text"] == 'print("hello world")'
        assert json.loads(request(f"api/preview?id={d}")[2])["text"] == "PDF indexed text content"
        stamp = p.stat()
        raw = p.read_bytes()
        p.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
        os.utime(p, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert request(f"api/thumb?id={f}")[0] == 404
    finally:
        server.server_close()
        thread.join(5)


def test_sealed_never_reads_raw_png_or_empty_text(tmp_path, monkeypatch):
    cfg = IndexConfig(home=tmp_path / "home")
    cfg.ensure_home()
    e = HashingEmbedder()
    p = tmp_path / "pic.png"
    Image.new("RGB", (16, 16)).save(p)
    txt = tmp_path / "note.txt"
    txt.write_text("raw text is not an authorized sealed preview")
    with Store(cfg.db_path, e.name, e.dim) as s:
        f = add(s, p, "image")
        t = add(s, txt, "text")
        s.set_meta("sealed", "1")
    monkeypatch.setattr(
        image_service,
        "_verified_raw",
        lambda *args: (_ for _ in ()).throw(AssertionError("raw path accessed")),
    )

    def reader():
        return Store(cfg.db_path, e.name, e.dim, readonly=True)

    assert image_service.thumbnail(reader, f, cfg, preview=True) is None
    assert image_service.file_preview(reader, t, 80, "", str, cfg)["text"] == ""


def test_locked_cached_thumbnail_is_not_replaced_with_raw(tmp_path, monkeypatch):
    cfg = IndexConfig(home=tmp_path / "home")
    cfg.ensure_home()
    e = HashingEmbedder()
    p = tmp_path / "pic.png"
    Image.new("RGB", (16, 16)).save(p)
    with Store(cfg.db_path, e.name, e.dim) as s:
        f = add(s, p, "image")

    def locked(*args):
        raise vault.VaultError("locked")

    monkeypatch.setattr(Store, "thumb", locked)
    monkeypatch.setattr(
        image_service,
        "_verified_raw",
        lambda *args: (_ for _ in ()).throw(AssertionError("raw path accessed")),
    )
    assert (
        image_service.thumbnail(
            lambda: Store(cfg.db_path, e.name, e.dim, readonly=True), f, cfg, preview=True
        )
        is None
    )


def test_native_and_hover_limits_and_cached_fast_path(tmp_path):
    cfg = IndexConfig(home=tmp_path / "home")
    cfg.ensure_home()
    e = HashingEmbedder()
    p = tmp_path / "large.png"
    Image.new("RGBA", (1200, 800), (12, 34, 56, 70)).save(p)
    cached = io.BytesIO()
    Image.new("RGB", (160, 100), (12, 34, 56)).save(cached, format="JPEG")
    with Store(cfg.db_path, e.name, e.dim) as s:
        f = add(s, p, "image")
        stamp = p.stat()
        s.upsert_image(
            str(p),
            f,
            hashlib.sha256(p.read_bytes()).digest(),
            1200,
            800,
            stamp.st_size,
            stamp.st_mtime,
            cached.getvalue(),
            None,
            None,
            None,
        )
        giant = tmp_path / "oversized.png"
        Image.new("L", (3000, 3000)).save(giant)
        g = add(s, giant, "image")

    def reader():
        return Store(cfg.db_path, e.name, e.dim, readonly=True)

    assert image_service.thumbnail(reader, f, cfg) == cached.getvalue()
    info = image_service.file_preview(reader, f, 100, "", str, cfg)
    assert info["image"]["width"] == 1200
    assert info["image"]["ocr"] == ""
    assert info["preview_reason"] is None
    native = Image.open(io.BytesIO(image_service.thumbnail(reader, f, cfg, native=True)))
    hover = Image.open(io.BytesIO(image_service.thumbnail(reader, f, cfg, preview=True)))
    assert native.size == (320, 213) and native.mode == "RGBA"
    assert hover.size == (960, 640) and hover.mode == "RGBA"
    assert native.getpixel((30, 30))[3] == hover.getpixel((30, 30))[3] == 70
    assert image_service.thumbnail(reader, g, cfg) is None
    p.unlink()
    assert image_service.thumbnail(reader, f, cfg, preview=True) == cached.getvalue()

def test_privacy_and_vault_policy_cover_all_ocr_preview_routes(tmp_path, monkeypatch):
    cfg = IndexConfig(home=tmp_path / "home")
    cfg.ensure_home()
    embedder = HashingEmbedder()
    plain = tmp_path / "plain.png"
    secret = tmp_path / "passwords" / "hidden.png"
    secret.parent.mkdir()
    for path in (plain, secret):
        Image.new("RGB", (10, 10)).save(path)
    box = json.dumps([{"text": "ocr-content", "x": 1, "y": 2, "w": 3, "h": 4}])
    with Store(cfg.db_path, embedder.name, embedder.dim) as store:
        public_id = add(store, plain, "image")
        private_id = add(store, secret, "image")
        for path, file_id in ((plain, public_id), (secret, private_id)):
            stamp = path.stat()
            digest = hashlib.sha256(path.read_bytes()).digest()
            store.upsert_image(str(path), file_id, digest, 10, 10, stamp.st_size,
                               stamp.st_mtime, b"thumb", "ocr-content", "test",
                               None, ocr_boxes=box)

    server, base = api.start_server(cfg.db_path, cfg, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(path):
        with urlopen(base + path, timeout=10) as response:
            return json.loads(response.read())

    try:
        # An image indexed before privacy was enabled must not leak via the
        # gallery/boxes endpoints while its ordinary preview hides content.
        assert request(f"api/preview?id={private_id}")["preview_reason"] == "privacy"
        gallery = {row["file_id"]: row for row in request("api/images")["images"]}
        assert gallery[public_id]["ocr"] == "ocr-content"
        assert gallery[private_id]["ocr"] == ""
        assert request(f"api/ocr-boxes?id={private_id}")["boxes"] == []
        assert request(f"api/ocr-boxes?id={public_id}")["boxes"][0]["text"] == "ocr-content"
        cfg.privacy = False
        gallery = {row["file_id"]: row for row in request("api/images")["images"]}
        assert gallery[private_id]["ocr"] == "ocr-content"
        assert request(f"api/ocr-boxes?id={private_id}")["boxes"][0]["text"] == "ocr-content"
        cfg.privacy = True
    finally:
        server.server_close()
        thread.join(5)

    # Simulate previously encrypted fields with unavailable key. Metadata
    # should stay usable; locked OCR data must never crash the whole gallery.
    key = vault.Vault(b"X" * 32)
    with Store(cfg.db_path, embedder.name, embedder.dim) as store:
        store.conn.execute(
            "UPDATE images SET ocr_text=?, ocr_boxes=? WHERE file_id=?",
            (key.seal(b"ocr-content"), key.seal(box.encode()), public_id),
        )
        store.commit()

    def reader():
        return Store(cfg.db_path, embedder.name, embedder.dim, readonly=True)

    monkeypatch.setattr(vault, "current", lambda: None)
    gallery = image_service.image_page(reader, 10, 0, str, cfg)
    assert all(row["ocr"] == "" for row in gallery["images"])
    assert image_service.ocr_boxes(reader, public_id, "", cfg)["boxes"] == []


def test_thumbnail_fallback_rechecks_privacy_after_raw_decode(tmp_path, monkeypatch):
    cfg = IndexConfig(home=tmp_path / "home", privacy=False)
    cfg.ensure_home()
    embedder = HashingEmbedder()
    path = tmp_path / "passwords" / "private.png"
    path.parent.mkdir()
    Image.new("RGB", (10, 10)).save(path)
    with Store(cfg.db_path, embedder.name, embedder.dim) as store:
        file_id = add(store, path, "image")
        stamp = path.stat()
        store.upsert_image(str(path), file_id, hashlib.sha256(path.read_bytes()).digest(),
                           10, 10, stamp.st_size, stamp.st_mtime, b"old-thumbnail",
                           None, None, None)

    def toggle_privacy(*args):
        cfg.privacy = True
        return None  # raw decode was correctly rejected by the new setting

    monkeypatch.setattr(image_service, "_raw_image", toggle_privacy)
    assert image_service.thumbnail(
        lambda: Store(cfg.db_path, embedder.name, embedder.dim, readonly=True),
        file_id, cfg, preview=True,
    ) is None


def test_ocr_boxes_malformed_legacy_shape_is_ignored(tmp_path):
    cfg = IndexConfig(home=tmp_path / "home")
    cfg.ensure_home()
    embedder = HashingEmbedder()
    path = tmp_path / "plain.png"
    Image.new("RGB", (10, 10)).save(path)
    with Store(cfg.db_path, embedder.name, embedder.dim) as store:
        file_id = add(store, path, "image")
        stamp = path.stat()
        store.upsert_image(str(path), file_id, hashlib.sha256(path.read_bytes()).digest(),
                           10, 10, stamp.st_size, stamp.st_mtime, b"thumb",
                           None, None, None, ocr_boxes=json.dumps({"unexpected": "shape"}))
    assert image_service.ocr_boxes(
        lambda: Store(cfg.db_path, embedder.name, embedder.dim, readonly=True), file_id,
        "anything",
    )["boxes"] == []

@pytest.mark.parametrize("preview", [False, True])
def test_thumbnail_never_falls_back_to_replaced_row(tmp_path, monkeypatch, preview):
    cfg = IndexConfig(home=tmp_path / "home")
    cfg.ensure_home()
    embedder = HashingEmbedder()
    path = tmp_path / "plain.png"
    Image.new("RGB", (10, 10)).save(path)
    with Store(cfg.db_path, embedder.name, embedder.dim) as store:
        file_id = add(store, path, "image")
        stamp = path.stat()
        store.upsert_image(str(path), file_id, hashlib.sha256(path.read_bytes()).digest(),
                           10, 10, stamp.st_size, stamp.st_mtime, b"old-thumbnail",
                           None, None, None)

    def replace_row():
        Image.new("RGB", (20, 20)).save(path)
        with Store(cfg.db_path, embedder.name, embedder.dim) as writer:
            assert add(writer, path, "image") == file_id

    if preview:
        def interleaved_raw(*_):
            replace_row()
            return None
        monkeypatch.setattr(image_service, "_raw_image", interleaved_raw)
    else:
        original = Store.thumb
        def interleaved_cache(store, ident):
            value = original(store, ident)
            replace_row()
            return value
        monkeypatch.setattr(Store, "thumb", interleaved_cache)
    assert image_service.thumbnail(
        lambda: Store(cfg.db_path, embedder.name, embedder.dim, readonly=True),
        file_id, cfg, preview=preview,
    ) is None
