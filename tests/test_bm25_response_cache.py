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


@pytest.mark.parametrize("batched", ["0", "1"])
def test_sealed_single_reindex_rejects_warm_ranker_at_same_file_stamp(tmp_path, monkeypatch, batched):
    import struct

    from core import vault
    from core.indexer import index_single, run_index

    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")
    monkeypatch.setenv("AUTOFIND_BATCH_CONTENT_REVISION", batched)
    monkeypatch.setattr(store.Store, "_stamps", lambda self: (1, 1))
    store.clear_bm25_cache()
    prior_vault = vault.current()
    vault.install(vault.Vault(b"A" * 32))
    e = HashingEmbedder()
    root = tmp_path / "tree"
    root.mkdir()
    path = root / "doc.txt"
    path.write_text("olderword " * 24, encoding="utf-8")
    config = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    try:
        with store.Store(config.db_path, e.name, e.dim) as writer:
            run_index([root], config, writer, e, workers=1)
            writer.seal_index()
            with store.Store(config.db_path, e.name, e.dim, readonly=True, ram_bm25=True) as reader:
                old = reader.inram_bm25()
                assert old is not None and old.search("olderword", 3)
                writer.save_search_query("history without a content change")
                writer.commit()
                assert reader.inram_bm25() is old
                path.write_text("newerword " * 24, encoding="utf-8")
                index_single(writer, e, path, config)
                assert reader.file_text(int(reader.get_file(str(path))["id"])) == ("newerword " * 24).strip()
                assert reader.inram_bm25(wait=0) is not old
                # The earlier query is finished; release its old mmap so
                # Windows can atomically replace the encrypted sidecar.
                del old
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    ranker = reader.inram_bm25(wait=0)
                    if ranker is not None:
                        break
                    time.sleep(.01)
                else:
                    pytest.fail("sealed fixture BM25 did not finish")
                assert ranker.search("newerword", 3)
                assert not ranker.search("olderword", 3)
                # Wait until publication of the encrypted mmap sidecar, not
                # merely the preceding in-memory ranker installation.
                with store._BM25_LOCK:
                    assert isinstance(store._BM25["index"], store.bm25mod.SealedSegmentBM25)
                    fp = reader._chunks_fingerprint()
                    assert tuple(store._BM25["index"].fingerprint) == fp
                    assert json.loads(reader.get_meta("bm25_sealed_fp")) == list(fp)
                    sidecar = writer._sealed_bm25_path().read_bytes()
                    magic_len = len(store.bm25mod.SEG_MAGIC)
                    assert sidecar.startswith(store.bm25mod.SEG_MAGIC)
                    header_len = struct.unpack_from("<Q", sidecar, magic_len)[0]
                    header_start = magic_len + 8
                    assert sidecar[header_start:header_start + header_len].startswith(vault.MAGIC)
                    assert b"newerword" not in sidecar and b"olderword" not in sidecar
                    assert not list(config.db_path.parent.glob(config.db_path.name + ".bm25.*"))
            store.clear_bm25_cache()
            with store.Store(config.db_path, e.name, e.dim, readonly=True, ram_bm25=True) as restarted:
                recovered = restarted.inram_bm25()
                assert isinstance(recovered, store.bm25mod.SealedSegmentBM25)
                assert recovered.search("newerword", 3) and not recovered.search("olderword", 3)
    finally:
        store.clear_bm25_cache()
        vault.install(prior_vault)


def test_sealed_receipt_does_not_commit_caller_or_pin_reader_on_busy_db(tmp_path, monkeypatch):
    import sqlite3

    db = tmp_path / "fixture.db"
    with store.Store(db) as writer, store.Store(db, readonly=True) as reader:
        fid = writer.upsert_file(str(tmp_path / "doc"), 10, 1, "fixture", "text")
        writer.replace_chunks(fid, "uncommitted")
        assert writer.conn.in_transaction and not reader.conn.in_transaction
        connect = sqlite3.connect

        def no_wait(path, *args, **kwargs):
            # Keep the actual SQLite contention failure deterministic/quick;
            # only the independent receipt connection gets a zero wait budget.
            if "mode=rw" in str(path):
                kwargs["timeout"] = 0.0
            return connect(path, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", no_wait)
        fp = (2, 1, 1, 123)
        writer._remember_sealed_fp(fp)
        assert writer.conn.in_transaction
        assert reader.get_file(str(tmp_path / "doc")) is None
        reader._remember_sealed_fp(fp)
        assert not reader.conn.in_transaction
        assert reader.get_meta("bm25_sealed_fp") is None
        writer.rollback()
        assert reader.get_file(str(tmp_path / "doc")) is None
        reader._remember_sealed_fp(fp)
        assert not reader.conn.in_transaction
        assert json.loads(reader.get_meta("bm25_sealed_fp")) == list(fp)


def test_late_sealed_receipt_does_not_recreate_removed_db(tmp_path):
    db = tmp_path / "fixture.db"
    with store.Store(db) as writer:
        pass
    db.unlink()
    writer._remember_sealed_fp((2, 1, 1, 123))
    assert not db.exists()


def test_sealed_http_reader_stays_unpinned_after_background_receipt(tmp_path, monkeypatch):
    from core import vault
    from core.indexer import run_index

    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")
    cfg = IndexConfig(home=tmp_path / "home", ocr_enabled=False)
    root = tmp_path / "tree"
    root.mkdir()
    (root / "doc.txt").write_text("olderword initialtoken " * 24, encoding="utf-8")
    e = HashingEmbedder()
    prior_vault = vault.current()
    store.clear_bm25_cache()
    server = thread = None
    try:
        with store.Store(cfg.db_path, e.name, e.dim) as writer:
            run_index([root], cfg, writer, e, workers=1)
            vault.enable(cfg.home)
            writer.seal_index()
            sidecar = writer._sealed_bm25_path()
        store.clear_bm25_cache()
        sidecar.unlink()  # synthetic profile: force the real background rebuild
        observed = []
        original = store.Store.inram_bm25

        def observe(reader, *args, **kwargs):
            if reader.path == cfg.db_path:
                observed.append((reader.readonly, reader.conn.in_transaction))
            return original(reader, *args, **kwargs)

        monkeypatch.setattr(store.Store, "inram_bm25", observe)
        server, base = api.start_server(cfg.db_path, cfg, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def search(word):
            with urllib.request.urlopen(base + "api/search?q=" + word + "&warmup=1", timeout=10) as response:
                return json.load(response)

        search("olderword")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with store._BM25_LOCK:
                if isinstance(store._BM25.get("index"), store.bm25mod.SealedSegmentBM25):
                    break
            time.sleep(.01)
        else:
            pytest.fail("sealed HTTP background sidecar did not publish")
        result = search("initialtoken")
        assert result["hits"]
        assert "initialtoken" in result["hits"][0]["snippet"].lower()
        assert len(observed) >= 2 and all(snapshot == (True, False) for snapshot in observed)
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)
        store.clear_bm25_cache()
        vault.install(prior_vault)
