import json

from core import image_service, user_data_service
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


def test_ocr_boxes_scalar_path_keeps_privacy_and_orphan_fallback(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    config = IndexConfig(home=tmp_path / "home")
    boxes = [{"x": 1, "y": 2, "w": 3, "h": 4, "text": "needle"}]
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        private = w.upsert_file(str(tmp_path / "passwords" / "hidden.png"), 1, 1, "h1", "image")
        public = w.upsert_file(str(tmp_path / "public.png"), 1, 1, "h2", "image")
        w.conn.executemany(
            "INSERT INTO images(path,file_id,width,height,ocr_boxes) VALUES(?,?,?,?,?)",
            [(str(tmp_path / "old-public.png"), private, 100, 200, json.dumps(boxes)),
             (str(tmp_path / "passwords" / "old-private.png"), public, 100, 200, json.dumps(boxes)),
             (str(tmp_path / "orphan.png"), 9999, 100, 200, json.dumps(boxes)),
             (str(tmp_path / "passwords" / "orphan.png"), 9998, 100, 200, json.dumps(boxes))],
        )
        w.commit()

    def reader():
        return Store(db, e.name, e.dim, readonly=True, ram_bm25=False)

    assert image_service.ocr_boxes(reader, private, "needle", config)["boxes"] == []
    assert len(image_service.ocr_boxes(reader, public, "needle", config)["boxes"]) == 1
    assert len(image_service.ocr_boxes(reader, 9999, "needle", config)["boxes"]) == 1
    assert image_service.ocr_boxes(reader, 9998, "needle", config)["boxes"] == []
    assert image_service.ocr_boxes(reader, 9997, "needle", config) == {
        "boxes": [], "width": 0, "height": 0,
    }


def test_notes_scalar_metadata_matches_legacy_and_keeps_orphans(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        for i in range(120):
            fid = w.upsert_file(str(tmp_path / f"dir{i%4}" / f"note-{i}.txt"), 1, 1, f"h{i}", "text")
            if i % 2:
                w.conn.execute("INSERT INTO notes(file_id,text,added_at) VALUES(?,?,?)",
                               (fid, f"note {i}", i % 9))
        w.commit()
        w.conn.execute("PRAGMA foreign_keys=OFF")
        w.conn.execute("INSERT INTO notes(file_id,text,added_at) VALUES(9999,'orphan',999)")
        w.commit()
        for limit in (1, 10, 100):
            expected = []
            rows = w.conn.execute(
                "SELECT n.file_id,n.text,n.added_at,f.path,f.name FROM notes n "
                "LEFT JOIN files f ON f.id=n.file_id ORDER BY n.added_at DESC LIMIT ?", (limit,),
            ).fetchall()
            for row in rows:
                expected.append({"file_id": int(row["file_id"]), "text": str(row["text"]),
                                 "added_at": float(row["added_at"] or 0.0),
                                 "path": row["path"] or "", "name": row["name"] or ""})
            actual = user_data_service.notes(
                lambda: Store(db, e.name, e.dim, readonly=True, ram_bm25=False),
                None, limit, str,
            )
            assert actual == {"notes": expected}
            assert actual["notes"][0]["path"] == ""
