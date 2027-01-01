"""FTS rebuilds bound retained strings without changing postings or rollback."""
from sys import getsizeof

import pytest

from core import store as mod


class RecordingConnection:
    def __init__(self, conn):
        self.conn = conn
        self.batches = []

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def executemany(self, sql, rows):
        rows = list(rows)
        self.batches.append(rows)
        return self.conn.executemany(sql, rows)


def _postings(conn):
    return (
        [tuple(row) for row in conn.execute("SELECT term,col,doc,cnt FROM chunks_vocab ORDER BY term,col")],
        [tuple(row) for row in conn.execute("SELECT rowid,rank FROM chunks_fts WHERE chunks_fts MATCH 'alpha' ORDER BY rank,rowid")],
        conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0],
    )


def test_fts_rebuild_byte_and_row_caps_preserve_exact_insert_order(tmp_path, monkeypatch):
    rows = [(1, "alpha \u6c49\u5b57 \U0001f600"), (2, "alpha beta" * 10), (3, "alpha report" * 100),
            (4, "alpha \u043e\u0442\u0447\u0435\u0442" * 12), (5, "alpha"), (6, "alpha next"), (7, "alpha last")]
    transformed = [(cid, mod.cjk_bigrams(text)) for cid, text in rows]
    monkeypatch.setattr(mod, "_iter_chunk_texts", lambda conn: iter(rows))
    with mod.Store(tmp_path / "fts.db", ram_bm25=False) as store:
        monkeypatch.setattr(mod, "_FTS_REBUILD_BATCH_BYTES", 2**30)
        mod._rebuild_fts(store.conn, batch=3)
        store.commit()
        expected = _postings(store.conn)
        cap = 600
        monkeypatch.setattr(mod, "_FTS_REBUILD_BATCH_BYTES", cap)
        recorder = RecordingConnection(store.conn)
        mod._rebuild_fts(recorder, batch=3)
        store.commit()
        assert [row for batch in recorder.batches for row in batch] == transformed
        assert all(len(batch) <= 3 for batch in recorder.batches)
        assert all(len(batch) == 1 or sum(getsizeof(text) for _, text in batch) <= cap
                   for batch in recorder.batches)
        assert (3, transformed[2][1]) in [batch[0] for batch in recorder.batches if len(batch) == 1]
        assert _postings(store.conn) == expected
        store.conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('integrity-check')")


def test_fts_rebuild_early_byte_flush_still_rolls_back_in_caller_transaction(tmp_path, monkeypatch):
    rows = [(1, "alpha original"), (2, "alpha another")]
    monkeypatch.setattr(mod, "_iter_chunk_texts", lambda conn: iter(rows))
    with mod.Store(tmp_path / "rollback.db", ram_bm25=False) as store:
        mod._rebuild_fts(store.conn)
        store.commit()
        expected = _postings(store.conn)

        def fail_late(conn):
            yield 1, "alpha replacement" * 100
            yield 2, "alpha replacement two" * 100
            raise RuntimeError("late read failed")

        monkeypatch.setattr(mod, "_iter_chunk_texts", fail_late)
        monkeypatch.setattr(mod, "_FTS_REBUILD_BATCH_BYTES", 128)
        store.conn.execute("BEGIN")
        recorder = RecordingConnection(store.conn)
        with pytest.raises(RuntimeError, match="late read failed"):
            mod._rebuild_fts(recorder)
        assert recorder.batches, "first bounded batch was actually inserted before failure"
        store.rollback()
        assert _postings(store.conn) == expected
