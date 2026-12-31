"""Fresh indexes omit NULL text-hash keys without changing stored rows or GC."""
from __future__ import annotations

from core.store import Store


def index_partial(store):
    return next(row[4] for row in store.conn.execute("PRAGMA index_list(file_rows)")
                if row[1] == "idx_files_text_hash")


def test_fresh_partial_index_uses_nonnull_lookup_and_preserves_gc(tmp_path):
    with Store(tmp_path / "index.db") as store:
        assert index_partial(store) == 1
        media = store.record_name_only(str(tmp_path / "movie.mp4"), 500, 1, "", "other")
        a = store.upsert_file(str(tmp_path / "a.txt"), 500, 1, "a", "text")
        b = store.upsert_file(str(tmp_path / "b.txt"), 500, 1, "b", "text")
        text = "sample invoice document body"
        store.replace_chunks(a, text, fresh=True)
        store.replace_chunks(b, text, fresh=True)
        store.commit()
        digest = store.conn.execute("SELECT text_hash FROM file_rows WHERE id=?", (a,)).fetchone()[0]
        plan = store.conn.execute("EXPLAIN QUERY PLAN SELECT 1 FROM files WHERE text_hash=? AND id<>? LIMIT 1",
                                  (digest, a)).fetchall()
        assert any("idx_files_text_hash" in row[3] for row in plan)
        assert store.conn.execute("SELECT COUNT(*) FROM file_rows WHERE text_hash IS NULL").fetchone()[0] == 1
        assert store.conn.execute("SELECT text_hash FROM file_rows WHERE id=?", (media,)).fetchone()[0] is None
        assert store.conn.execute("SELECT COUNT(*) FROM file_texts").fetchone()[0] == 1
        store.drop_file(a)
        store.commit()
        assert store.file_text(b) == text
        store.drop_file(b)
        store.commit()
        assert store.conn.execute("SELECT COUNT(*) FROM file_texts").fetchone()[0] == 0
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_open_existing_full_index_does_not_replace_it(tmp_path):
    path = tmp_path / "index.db"
    with Store(path) as store:
        store.conn.execute("DROP INDEX idx_files_text_hash")
        store.conn.execute("CREATE INDEX idx_files_text_hash ON file_rows(text_hash)")
        fid = store.record_name_only(str(tmp_path / "movie.mp4"), 500, 1, "", "other")
        assert index_partial(store) == 0
    before = path.stat().st_size
    with Store(path) as store:
        assert index_partial(store) == 0
        assert store.file_by_id(fid)["kind"] == "other"
    assert path.stat().st_size == before  # no index rebuilding/compaction on open
