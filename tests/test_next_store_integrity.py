from core import nameindex
from core.embed import HashingEmbedder
from core.search import search_page
from core.store import Store, reclassify_kinds


def test_other_writer_reuses_directory_id_without_corrupting_destination(tmp_path):
    p = tmp_path
    e = HashingEmbedder()
    with Store(p / "index.db", e.name, e.dim) as a, Store(p / "index.db", e.name, e.dim) as b:
        old = str(p / "A" / "old.txt")
        other = str(p / "B" / "next.txt")
        wanted = str(p / "A" / "next.txt")
        first = a.upsert_file(old, 10, 1, "old", "text")
        a.commit()
        b.drop_file(first)
        b.commit()
        second = b.upsert_file(other, 10, 2, "other", "text")
        b.replace_chunks(second, "other text")
        b.commit()
        got = a.upsert_file(wanted, 50, 5, "wanted", "text")
        a.replace_chunks(got, "wanted text")
        a.commit()
        assert got != second
        assert a.get_file(wanted)["id"] == got
        assert a.get_file(other)["id"] == second
        assert a.file_text(second) == "other text"
        assert a.file_text(got) == "wanted text"


def test_reclassify_rebuilds_persisted_name_index(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as w:
        fid = w.upsert_file(str(tmp_path / "old.png"), 100, 123, "synthetic", "other")
        w.commit()
        with Store(db, e.name, e.dim, readonly=True) as r:
            assert search_page(r, e, "type:image", limit=10, sort="name").total == 0
            assert nameindex.sidecar_exists(r)
            assert reclassify_kinds(db) == 1
            assert r.conn.execute("SELECT kind FROM files").fetchone()[0] == "image"
            nameindex.NAME_CACHE.clear()
            page = search_page(r, e, "type:image", limit=10, sort="name")
            assert page.total == 1 and page.hits[0].file_id == fid
    nameindex.NAME_CACHE.clear()


def test_direct_commit_and_rollback_cannot_reuse_wrong_directory(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as a, Store(db, e.name, e.dim) as b:
        first = a.upsert_file(str(tmp_path / "A" / "old.txt"), 10, 1, "old", "text")
        a.conn.commit()  # bypass facade
        b.drop_file(first)
        b.conn.commit()
        dest = b.upsert_file(str(tmp_path / "B" / "next.txt"), 10, 2, "other", "text")
        b.conn.commit()
        transient = str(tmp_path / "A" / "next.txt")
        a.upsert_file(transient, 50, 5, "wanted", "text")
        a.rollback()
        assert a.get_file(transient) is None
        assert a.get_file(str(tmp_path / "B" / "next.txt"))["id"] == dest
        assert a.get_file(str(tmp_path / "B" / "next.txt"))["sha256"] == "other"
        fid = a.upsert_file(transient, 50, 5, "wanted", "text")
        a.conn.commit()
        assert fid != dest
        assert a.get_file(transient)["id"] == fid


def test_relocation_after_external_directory_reuse(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as a, Store(db, e.name, e.dim) as b:
        old = a.upsert_file(str(tmp_path / "A" / "old.txt"), 10, 1, "old", "text")
        a.commit()
        b.drop_file(old)
        b.commit()
        other = b.upsert_file(str(tmp_path / "B" / "next.txt"), 10, 2, "other", "text")
        moving = b.upsert_file(str(tmp_path / "source" / "moving.txt"), 50, 5, "moving", "text")
        b.replace_chunks(moving, "keep this text")
        b.commit()
        target = str(tmp_path / "A" / "next.txt")
        assert a.relocate_stale("moving", target) == moving
        a.commit()
        assert a.get_file(target)["id"] == moving
        assert a.get_file(str(tmp_path / "B" / "next.txt"))["id"] == other
        assert a.file_text(moving) == "keep this text"
