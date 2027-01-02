"""A cold FTS5 page must not become a persistent stale warm-result cache."""
import json
import threading
import time
import urllib.request

import pytest

from core import api, store
from core.config import IndexConfig
from core.embed import HashingEmbedder


@pytest.mark.parametrize("clock", ["0", "1"])
def test_warm_ranker_publication_invalidates_cached_fts_page(tmp_path, monkeypatch, clock):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", clock)
    monkeypatch.setattr(store, "INRAM_BM25_MIN_CHUNKS", 1)
    cfg = IndexConfig(home=tmp_path / "home")
    cfg.ensure_home()
    e = HashingEmbedder()
    store.clear_bm25_cache()
    with store.Store(cfg.db_path, e.name, e.dim, ram_bm25=False) as w:
        for i in range(80):
            fid = w.upsert_file(str(tmp_path / f"document-{i:03}.txt"), 100, 1, str(i), "text")
            # SQLite strict AND and RAM BM25's per-token scoring are allowed
            # to produce different result universes; expose the transition.
            text = ("invoice report together" if i < 10 else
                    "invoice " * (1 + i % 4) if i < 45 else "report " * (1 + i % 3))
            w.replace_chunks(fid, text)
    started = threading.Event()
    release = threading.Event()
    original_build = store.bm25mod.InRamBM25.build

    def delayed_build(rows):
        started.set()
        if not release.wait(5):
            raise RuntimeError("test timed out waiting for build release")
        return original_build(rows)

    monkeypatch.setattr(store.bm25mod.InRamBM25, "build", staticmethod(delayed_build))
    calls = []
    original_run = api.Handler._run_search

    def counted(self, *args, **kwargs):
        calls.append(1)
        return original_run(self, *args, **kwargs)

    monkeypatch.setattr(api.Handler, "_run_search", counted)
    server, base = api.start_server(cfg.db_path, cfg, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def get(suffix=""):
        # No history mutation: this makes the cold response deterministic and
        # keeps its DB generation stamp unchanged across the BM25 publication.
        with urllib.request.urlopen(base + "api/search?q=invoice+report&warmup=1" + suffix,
                                    timeout=10) as r:
            return json.load(r)

    try:
        cold = get()
        assert started.wait(2)
        assert get() == cold and len(calls) == 1
        release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with store._BM25_LOCK:
                if store._BM25.get("index") is not None:
                    break
            time.sleep(.01)
        else:
            pytest.fail("warm BM25 ranker did not publish")
        warm = get()
        assert len(calls) == 2, "stale FTS page reused after in-memory BM25 publication"
        fresh = get("&nonce=separate-request")
        warm.pop("ms", None)
        fresh.pop("ms", None)
        cold.pop("ms", None)
        assert warm == fresh
        assert warm != cold, "fixture should expose cold vs warm candidate difference"
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.clear_bm25_cache()


def test_response_token_does_not_wait_behind_ranker_write():
    entered = threading.Event()
    release = threading.Event()
    done = threading.Event()
    result = []

    def writer():
        with store._BM25_LOCK:
            entered.set()
            release.wait(5)

    def reader():
        result.append(store.bm25_response_token())
        done.set()

    a = threading.Thread(target=writer, daemon=True)
    b = threading.Thread(target=reader, daemon=True)
    a.start()
    try:
        assert entered.wait(2)
        b.start()
        assert done.wait(.5), "response-stamp lookup waited for the ranker lock"
        assert result == [None]
    finally:
        release.set()
        a.join(2)
        b.join(2)
    assert store.bm25_response_token() is not None


@pytest.mark.parametrize("flush_rollback", [False, True])
def test_legacy_warm_bm25_rejects_replaced_content_at_same_file_stamp(tmp_path,monkeypatch,flush_rollback):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK","0")
    monkeypatch.setenv("AUTOFIND_BATCH_CONTENT_REVISION", "1" if flush_rollback else "0")
    monkeypatch.setattr(store,"INRAM_BM25_MIN_CHUNKS",1)
    monkeypatch.setattr(store.Store,"_stamps",lambda self:(1,1))
    e=HashingEmbedder()
    db=tmp_path/"fixture.db"
    store.clear_bm25_cache()
    def await_index(reader):
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            result=reader.inram_bm25(wait=0)
            if result is not None:
                return result
            time.sleep(.01)
        pytest.fail("fixture BM25 did not finish")
    try:
        with store.Store(db,e.name,e.dim) as writer:
            fid=writer.upsert_file(str(tmp_path/"doc"),10,1,"fixture","text")
            writer.replace_chunks(fid,"olderword")
            writer.commit()
            with store.Store(db,e.name,e.dim,readonly=True,ram_bm25=True) as reader:
                old=await_index(reader)
                assert old.search("olderword",3)
                writer.replace_chunks(fid,"newerword")
                if flush_rollback:
                    with pytest.raises(RuntimeError, match="abort"):
                        with writer.file_savepoint():
                            # Read flushes the pending revision, then rollback
                            # removes the SQL write but not the surviving file.
                            writer.get_meta("bm25_content_revision")
                            raise RuntimeError("abort")
                writer.commit()
                reader._ram_bm25=False
                # A CLI-style reader must not return the old, cached ranker.
                assert reader.inram_bm25() is not old
                reader._ram_bm25=True
                new=await_index(reader)
                assert new is not old
                assert not new.search("olderword",3)
                assert new.search("newerword",3)
    finally:
        store.clear_bm25_cache()


def test_content_revision_increases_when_wall_clock_repeats(tmp_path,monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK","0")
    monkeypatch.setattr(store.time,"time_ns",lambda:123456)
    e=HashingEmbedder()
    with store.Store(tmp_path/"fixture.db",e.name,e.dim,ram_bm25=False) as writer:
        fid=writer.upsert_file(str(tmp_path/"doc"),10,1,"fixture","text")
        writer.replace_chunks(fid,"olderword")
        before=writer._chunks_fingerprint()
        writer.replace_chunks(fid,"newerword")
        after=writer._chunks_fingerprint()
        assert before[:3]==after[:3]
        assert after[3]>before[3]
        writer.drop_file(fid)
        assert writer._chunks_fingerprint()[3]>after[3]


@pytest.mark.parametrize("batched", ["0", "1"])
def test_uncommitted_writer_does_not_publish_committed_text_under_future_revision(tmp_path, monkeypatch, batched):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")
    monkeypatch.setenv("AUTOFIND_BATCH_CONTENT_REVISION", batched)
    monkeypatch.setattr(store, "INRAM_BM25_MIN_CHUNKS", 1)
    monkeypatch.setattr(store.Store, "_stamps", lambda self: (1, 1))
    store.clear_bm25_cache()
    e = HashingEmbedder()
    db = tmp_path / "fixture.db"

    def await_index(reader):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            index = reader.inram_bm25(wait=0)
            if index is not None:
                return index
            time.sleep(.01)
        pytest.fail("fixture BM25 did not finish")

    try:
        with store.Store(db, e.name, e.dim, ram_bm25=True) as writer:
            fid = writer.upsert_file(str(tmp_path / "doc"), 10, 1, "fixture", "text")
            writer.replace_chunks(fid, "olderword")
            writer.commit()
            writer.replace_chunks(fid, "newerword")
            # The worker builds via another, read-only SQLite connection, so
            # it must not label committed old text with a future revision.
            writer.inram_bm25(wait=0)
            deadline = time.monotonic() + 5
            while store._BM25.get("building_fp") is not None and time.monotonic() < deadline:
                if store._BM25.get("index") is not None:
                    break
                time.sleep(.01)
            # The normal lexical candidate adapter still reads current
            # uncommitted content from the writer's local FTS table.
            from core.search_candidates import bm25_candidates
            assert bm25_candidates(writer, "newerword", 3, "newerword", lambda text: text)
            assert not bm25_candidates(writer, "olderword", 3, "olderword", lambda text: text)
            writer.commit()
            with store.Store(db, e.name, e.dim, readonly=True, ram_bm25=True) as reader:
                index = await_index(reader)
                assert index.search("newerword", 3)
                assert not index.search("olderword", 3)
    finally:
        store.clear_bm25_cache()


def test_pinned_read_snapshot_does_not_build_ranker_from_later_commit(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")
    monkeypatch.setattr(store, "INRAM_BM25_MIN_CHUNKS", 1)
    store.clear_bm25_cache()
    e = HashingEmbedder()
    db = tmp_path / "fixture.db"
    try:
        with store.Store(db, e.name, e.dim, ram_bm25=True) as writer:
            fid = writer.upsert_file(str(tmp_path / "doc"), 10, 1, "fixture", "text")
            writer.replace_chunks(fid, "olderword")
            writer.commit()
            with store.Store(db, e.name, e.dim, readonly=True, ram_bm25=True) as reader:
                reader.conn.execute("BEGIN")
                assert reader.file_text(fid) == "olderword"
                writer.replace_chunks(fid, "newerword")
                writer.commit()
                assert reader.file_text(fid) == "olderword"
                # A shared background ranker would read the later committed
                # rows, not the snapshot held by this reader.
                reader.inram_bm25(wait=0)
                deadline = time.monotonic() + 5
                while store._BM25.get("building_fp") is not None and time.monotonic() < deadline:
                    if store._BM25.get("index") is not None:
                        break
                    time.sleep(.01)
                assert store._BM25.get("index") is None
                assert reader.bm25("olderword", 3)
                assert not reader.bm25("newerword", 3)
                reader.conn.rollback()
                assert reader.file_text(fid) == "newerword"
    finally:
        store.clear_bm25_cache()
