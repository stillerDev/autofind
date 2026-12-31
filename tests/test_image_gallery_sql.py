import sqlite3
from types import SimpleNamespace

from core.embed import HashingEmbedder
from core.store import Store


def test_image_rows_bounded_probe_and_full_fallback_are_exact(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        w.conn.execute("INSERT INTO dirs(dir_id,path) VALUES(1,?)", (str(tmp_path),))
        w.conn.executemany(
            "INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at) "
            "VALUES (?,1,?,100,?,x'01',?,1)",
            [(i, f"file-{i}.png" if i % 2 == 0 else f"file-{i}.txt",
              i // 10, "image" if i % 2 == 0 else "text") for i in range(1, 5001)],
        )
        w.conn.executemany(
            "INSERT INTO images(id,path,file_id,width,height,ocr_text) VALUES(?,?,?,?,?,?)",
            [(i, str(tmp_path / f"file-{i}.png"), i, 100, 200, f"OCR {i}") for i in range(2, 5001, 2)],
        )
        w.commit()
        # Missing file IDs, NULL file IDs and malformed orphan file rows
        # must retain their canonical LEFT JOIN position at the tail.
        w.conn.execute("PRAGMA foreign_keys=OFF")
        w.conn.execute(
            "INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at) "
            "VALUES(7000,99,'orphan.png',1,9999,x'01','image',1)"
        )
        w.conn.executemany(
            "INSERT INTO images(id,path,file_id,width,height,ocr_text) VALUES(?,?,?,?,?,?)",
            [(6001, str(tmp_path / "missing.png"), 99999, 1, 1, b"encrypted"),
             (6002, str(tmp_path / "null.png"), None, 1, 1, None),
             (6003, str(tmp_path / "orphan.png"), 7000, 1, 1, "orphan")],
        )
        w.commit()
        with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
            def reference(limit, offset):
                return r.conn.execute(
                    "SELECT i.id, i.path, i.width, i.height, i.ocr_text, i.file_id, f.mtime "
                    "FROM images i LEFT JOIN files f ON f.id=i.file_id "
                    "ORDER BY f.mtime DESC LIMIT ? OFFSET ?", (limit, offset),
                ).fetchall()

            def verify(limit, offset, expect_probe):
                expected = reference(limit, offset)
                statements = []
                r.conn.set_trace_callback(statements.append)
                try:
                    actual = r.image_rows(limit, offset)
                finally:
                    r.conn.set_trace_callback(None)
                assert [tuple(row) for row in actual] == [tuple(row) for row in expected]
                assert any("idx_files_mtime" in sql for sql in statements) == expect_probe
                return statements

            statements = verify(60, 0, True)
            assert not any("CASE WHEN d.dir_id" in sql for sql in statements)
            verify(200, 1500, True)
            verify(60, 2200, False)
            verify(60, 2480, False)
            verify(60, 9999, False)
            verify(0, 0, False)
            # If a timestamp tie spans the cutoff, no partial tie may count
            # as a proof. It must take the exact complete fallback.
            w.conn.execute("UPDATE file_rows SET mtime=42")
            w.commit()
            statements = verify(60, 0, True)
            assert any("CASE WHEN d.dir_id" in sql for sql in statements)
            # The newest 4096 files are non-images, so the probe stays
            # bounded and must return the older image page via fallback.
            w.conn.executemany(
                "INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at) "
                "VALUES(?,1,?,1,100,x'01','text',1)",
                [(i, f"later-{i}.txt") for i in range(10000, 14200)],
            )
            w.commit()
            statements = verify(60, 0, True)
            assert any("CASE WHEN d.dir_id" in sql for sql in statements)


def test_image_rows_legacy_files_table():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("CREATE TABLE files(id INTEGER PRIMARY KEY,mtime REAL)")
        conn.execute(
            "CREATE TABLE images(id INTEGER PRIMARY KEY,path TEXT,width INTEGER,height INTEGER,"
            "ocr_text TEXT,file_id INTEGER)"
        )
        conn.executemany("INSERT INTO files VALUES(?,?)", [(1, 5), (2, 10)])
        conn.executemany("INSERT INTO images VALUES(?,?,?,?,?,?)", (
            (1, "a.png", 1, 1, "a", 1), (2, "b.png", 1, 1, "b", 2),
            (3, "missing.png", 1, 1, None, 999),
        ))
        rows = Store.image_rows(SimpleNamespace(conn=conn), 2, 0)
        assert [row["id"] for row in rows] == [2, 1]
    finally:
        conn.close()
