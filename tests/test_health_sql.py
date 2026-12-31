from unittest.mock import patch

from core import system_status
from core.embed import HashingEmbedder
from core.store import Store


def test_health_and_orphan_diagnostics_preserve_canonical_file_view(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        fid = w.upsert_file(str(tmp_path / "valid.txt"), 10, 5, "valid", "text")
        w.replace_chunks(fid, "valid text")
        w.conn.execute("UPDATE file_rows SET indexed_at=123 WHERE id=?", (fid,))
        w.commit()
        w.conn.execute("PRAGMA foreign_keys=OFF")
        # A file row whose directory disappeared is absent from the canonical
        # files view. Neither health nor integrity checks may count it live.
        w.conn.execute(
            "INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at) "
            "VALUES(7000,9999,'orphan.txt',10,9999,x'01','text',9999)"
        )
        w.conn.executemany("INSERT INTO chunks(file_id,ord,start,len) VALUES(?,0,0,1)",
                           [(7000,), (7001,)])
        w.conn.executemany("INSERT INTO images(path,file_id,width,height) VALUES(?,?,1,1)",
                           [(str(tmp_path / "a.png"), 7000),
                            (str(tmp_path / "b.png"), 7001),
                            (str(tmp_path / "c.png"), None),
                            (str(tmp_path / "d.png"), fid)])
        w.commit()
        expected_chunks = w.conn.execute(
            "SELECT COUNT(*) FROM chunks c LEFT JOIN files f ON f.id=c.file_id WHERE f.id IS NULL"
        ).fetchone()[0]
        expected_images = w.conn.execute(
            "SELECT COUNT(*) FROM images i LEFT JOIN files f ON f.id=i.file_id WHERE f.id IS NULL"
        ).fetchone()[0]
        assert expected_chunks == 2 and expected_images == 3

    def reader():
        return Store(db, e.name, e.dim, readonly=True, ram_bm25=False)

    with patch.object(system_status.time, "time", return_value=200.0):
        report = system_status.health_report(reader, started=100.0, working=lambda: True)
    assert report["files"] == 1
    assert report["last_index_age_s"] == 77.0
    assert report["uptime_s"] == 100.0
    assert report["working"] is True
    with reader() as r:
        result = r.self_test()
        assert result["ok"] is False
        assert result["issues"] == ["2 orphan chunks", "3 orphan images"]


def test_health_empty_index_has_no_freshness_age(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False):
        pass
    with patch.object(system_status.time, "time", return_value=100.0):
        report = system_status.health_report(
            lambda: Store(db, e.name, e.dim, readonly=True, ram_bm25=False),
            started=0, working=lambda: False,
        )
    assert report["files"] == 0
    assert report["last_index_age_s"] is None
    assert report["working"] is False
