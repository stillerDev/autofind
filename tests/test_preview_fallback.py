import hashlib
import io
import json
import os
import threading
from urllib.error import HTTPError
from urllib.request import urlopen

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
