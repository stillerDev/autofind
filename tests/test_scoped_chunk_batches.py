"""Regression coverage for exact scoped chunk nomination and cold FTS top-k."""

import sqlite3

from core.embed import HashingEmbedder
from core.store import Store


def test_scoped_chunk_mapping_and_fts_batches_match_legacy(tmp_path):
    e = HashingEmbedder()
    with Store(tmp_path / "scoped.db", e.name, e.dim, ram_bm25=False) as store:
        ids = []
        for i in range(2105):
            fid = store.upsert_file(str(tmp_path / f"doc{i}.txt"), 10, 1, str(i), "text")
            ids.append(fid)
            if i % 11:
                store.replace_chunks(
                    fid, ["invoice project " * (1 + i % 4), "invoice report", "rare" if i % 7 else "invoice"], None
                )
        store.commit()
        scope = set(ids[::2]) | set(ids[1:800]) | {-1, 999999}
        # Existing ascending 500-file batch behavior, including cap boundaries.
        expected = []
        ordered = sorted(scope)
        for start in range(0, len(ordered), 500):
            batch = ordered[start:start + 500]
            marks = ",".join("?" for _ in batch)
            expected.extend(int(row[0]) for row in store.conn.execute(
                f"SELECT id FROM chunks WHERE file_id IN ({marks})", batch
            ))
        assert store.scoped_chunk_ids(scope) == expected
        assert store.scoped_chunk_ids(scope, limit=len(expected)) == expected
        assert store.scoped_chunk_ids(scope, limit=len(expected) - 1) is None
        assert store.scoped_chunk_ids(set()) == []
        assert store.conn.row_factory is sqlite3.Row

        for selected in (set(ids[:499]), scope, set(ids)):
            for match in ('"invoice"*', '"invoice"* OR "rare"*', '"project"* AND "report"*', '"absent"*'):
                for limit in (1, 200, 3000):
                    candidate = store.bm25_scoped(match, limit, selected)
                    # Explicit lower SQLite parameter bound forces original
                    # 500-file FTS scan and merge, as on old SQLite builds.
                    old = store.conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 502)
                    try:
                        baseline = store.bm25_scoped(match, limit, selected)
                    finally:
                        store.conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, old)
                    assert candidate == baseline

        # Same exact handling for pending writes and invalid MATCH expressions.
        fid = ids[-1]
        assert store.bm25_scoped('"never-before"*', 10, set(ids)) == []
        store.replace_chunks(fid, ["never-before"], None)
        assert store.bm25_scoped('"never-before"*', 10, set(ids))
        assert store.bm25_scoped('"', 20, set(ids)) == []


def test_scoped_fts_range_matches_global_scores_and_reindexed_chunks(tmp_path):
    e = HashingEmbedder()
    with Store(tmp_path / "range.db", e.name, e.dim, ram_bm25=False) as store:
        ids = []
        for i in range(600):
            fid = store.upsert_file(str(tmp_path / f"doc{i}.txt"), 10, 1, str(i), "text")
            ids.append(fid)
            if i % 11:
                store.replace_chunks(fid, ["invoice project " * (1 + i % 3), "invoice report"], None)
        store.commit()
        # Replacing a low-ID file can put its chunks at the opposite end of
        # the FTS rowid range; the same-statement endpoints still cover them.
        store.replace_chunks(ids[3], ["invoice revised", "invoice project invoice"], None)
        store.commit()
        traces = []
        store.conn.set_trace_callback(traces.append)
        try:
            for scope in ({ids[0]}, {ids[3]}, set(ids[:20]), {ids[1], ids[-1]}, {-1}):
                for query in ('"invoice"*', '"invoice"* OR "project"*', '"absent"*'):
                    for limit in (1, 200, 0, -1):
                        marks = ",".join("?" for _ in scope)
                        baseline = store.conn.execute(
                            "SELECT f.rowid, bm25(chunks_fts) FROM chunks_fts f CROSS JOIN chunks c "
                            "WHERE chunks_fts MATCH ? AND c.id=f.rowid "
                            f"AND c.file_id IN ({marks}) ORDER BY 2,1 LIMIT ?",
                            (query, *scope, limit),
                        ).fetchall()
                        expected = [(int(r[0]), float(r[1])) for r in baseline][:limit]
                        traces.clear()
                        assert store.bm25_scoped(query, limit, scope) == expected
                        used_range = any("WITH scoped(fid)" in statement for statement in traces)
                        assert used_range == (limit > 0 and max(scope) - min(scope) <= 512)
                        assert store.conn.row_factory is sqlite3.Row
            assert store.bm25_scoped('"', 20, {ids[1]}) == []
            assert store.bm25_scoped('"invoice"*', 20, set()) == []
        finally:
            store.conn.set_trace_callback(None)
