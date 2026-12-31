"""Fresh digests index excludes only unhashed sentinels, not real duplicates."""
from __future__ import annotations

import hashlib

from core.finders import duplicates
from core.store import Store


def partial(store: Store) -> int:
    return next(row[4] for row in store.conn.execute("PRAGMA index_list(file_rows)")
                if row[1] == "idx_files_sha256")


def test_fresh_partial_sha_index_and_exact_duplicate_results(tmp_path):
    with Store(tmp_path / "index.db") as store:
        assert partial(store) == 1
        digest = hashlib.sha256(b"same content").digest()
        for name, value in (("unknown1.bin", ""), ("unknown2.bin", b""),
                            ("same1.txt", digest), ("same2.txt", digest)):
            store.record_name_only(str(tmp_path / name), 500, 1, value, "other")
        store.commit()
        plan = store.conn.execute(
            "EXPLAIN QUERY PLAN SELECT id,path FROM files WHERE sha256=? AND length(sha256)>0", (digest,)
        ).fetchall()
        assert any("idx_files_sha256" in row[3] for row in plan)
        result = duplicates(store.conn, 10)
        assert {item.name for item in result} == {"same1.txt", "same2.txt"}
        assert all(item.score == 2 for item in result)
        # Both grouping and lookup can use the same nonempty digest index.
        plan = store.conn.execute(
            "EXPLAIN QUERY PLAN SELECT f.id FROM files f JOIN ("
            "SELECT sha256,COUNT(*) copies FROM files WHERE length(sha256)>0 "
            "GROUP BY sha256 HAVING COUNT(*)>1) d ON d.sha256=f.sha256 "
            "WHERE length(f.sha256)>0 ORDER BY d.copies DESC,f.size DESC LIMIT 10"
        ).fetchall()
        assert sum("idx_files_sha256" in row[3] for row in plan) >= 2, [tuple(row) for row in plan]
        # Switching to the existing full index does not change order or values.
        store.conn.execute("DROP INDEX idx_files_sha256")
        store.conn.execute("CREATE INDEX idx_files_sha256 ON file_rows(sha256)")
        assert duplicates(store.conn, 10) == result


def test_reopen_existing_full_sha_index_leaves_it_unchanged(tmp_path):
    path = tmp_path / "index.db"
    with Store(path) as store:
        store.conn.execute("DROP INDEX idx_files_sha256")
        store.conn.execute("CREATE INDEX idx_files_sha256 ON file_rows(sha256)")
        store.record_name_only(str(tmp_path / "unknown.bin"), 500, 1, "", "other")
    before = path.stat().st_size
    with Store(path) as store:
        assert partial(store) == 0
        assert store.conn.execute("SELECT length(sha256) FROM file_rows").fetchone()[0] == 0
    assert path.stat().st_size == before
