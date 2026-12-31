"""Optimized chunk count/MAX fingerprint keeps the original row facts."""

from core import bm25, store_generation
from core.embed import HashingEmbedder
from core.store import Store


def _original(store, clock=None):
    row = store.conn.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM chunks").fetchone()
    fp = (int(bm25.BM25_LAYOUT), int(row[0]), int(row[1]),
          int(store.get_meta("bm25_content_revision") or 0))
    return (*fp, *store_generation.fingerprint_words(clock)) if clock is not None else fp


def test_chunk_fingerprint_same_row_facts_after_mutations(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "1")
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim, ram_bm25=False) as store:
        def check():
            assert store._chunks_fingerprint() == _original(store)
            clock = store.generation_token("content")
            if clock is not None:
                assert store._chunks_fingerprint(clock) == _original(store, clock)

        check()
        a = store.upsert_file(str(tmp_path / "a.txt"), 20, 1, "a", "text")
        store.replace_chunks(a, ["invoice alpha", "report beta"], None)
        store.commit()
        check()
        b = store.upsert_file(str(tmp_path / "b.txt"), 20, 1, "b", "text")
        store.replace_chunks(b, ["project", "gamma", "delta"], None)
        store.commit()
        check()
        before = store._chunks_fingerprint()
        store.replace_chunks(b, ["different", "same", "count"], None)
        store.commit()
        check()
        assert store._chunks_fingerprint() != before
        store.drop_file(a)
        store.commit()
        check()
        store.drop_file(b)
        store.commit()
        check()
        assert store._chunks_fingerprint()[1:3] == (0, 0)
