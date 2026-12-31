import numpy as np
import pytest

from core import packed_content as pc
from core.embed import HashingEmbedder
from core.search import search_page
from core.store import Store, clear_text_caches


@pytest.fixture
def stores(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_RAM_FILTER", "1")
    monkeypatch.setattr(pc, "MIN_CANDIDATES", 1)
    p = tmp_path / "index.db"
    e = HashingEmbedder()
    w = Store(p, e.name, e.dim)
    files = ["SECRET", "public", "\u039f\u03a3", "\u0130stanbul", "alpha", "beta", "a\0b", ""]
    ids = []
    for i, txt in enumerate(files):
        fid = w.upsert_file(str(tmp_path / f"doc{i}.txt"), 100, i, f"sha{i}", "text")
        w.replace_chunks(fid, txt)
        ids.append(fid)
    w.commit()
    r = Store(p, e.name, e.dim, readonly=True)
    yield r, w, np.array(ids), e
    clear_text_caches()
    r.close()
    w.close()


def canon(r, ids, terms):
    got = {
        fid
        for fid, txt in r.iter_file_texts(ids.tolist())
        if not any(t.lower() in txt.lower() for t in terms)
    }
    return np.isin(ids, list(got))


def test_unicode_boundaries_budget_and_queries(stores, monkeypatch):
    r, _w, ids, _e = stores
    # Lowercasing must happen after all text blocks have been joined.
    for terms in [
        ["secret"],
        ["\u03bf\u03c2"],
        ["i\u0307st"],
        ["alphabeta"],
        ["strasse"],
        ["secret", "public"],
    ]:
        assert np.array_equal(r.packed_negative_mask(ids, terms), canon(r, ids, terms))
    for terms in [["\0"], [""], ["\ud800"]]:
        assert r.packed_negative_mask(ids, terms) is None
    clear_text_caches()
    monkeypatch.setattr(pc, "BUDGET", 8)
    assert r.packed_negative_mask(ids, ["secret"]) is None


def test_mutations_and_replacement(stores, monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")  # legacy owner-specific cache
    r, w, ids, e = stores
    first = r.packed_negative_mask(ids, ["secret"])
    assert not first[0]
    w.replace_chunks(int(ids[0]), "public")
    w.commit()
    assert r.packed_negative_mask(ids, ["secret"]) is None
    assert np.array_equal(r.packed_negative_mask(ids, ["secret"]), canon(r, ids, ["secret"]))
    w.drop_file(int(ids[1]))
    w.commit()
    assert r.packed_negative_mask(ids, ["secret"]) is None
    assert np.array_equal(
        r.packed_negative_mask(ids[2:], ["secret"]), canon(r, ids[2:], ["secret"])
    )
    r2 = Store(r.path, e.name, e.dim, readonly=True)
    try:
        assert r2.packed_negative_mask(ids[2:], ["secret"]) is None  # old owner invalidation
        assert np.array_equal(
            r2.packed_negative_mask(ids[2:], ["secret"]), canon(r2, ids[2:], ["secret"])
        )
    finally:
        r2.close()
    assert pc._active is None


def test_concurrent_external_commit_during_build(stores, monkeypatch):
    r, w, ids, _e = stores
    orig = pc.decode
    calls = 0

    def raced(row):
        nonlocal calls
        calls += 1
        if calls == 2:
            w.replace_chunks(int(ids[0]), "public")
            w.commit()
        return orig(row)

    with monkeypatch.context() as m:
        m.setattr(pc, "decode", raced)
        assert r.packed_negative_mask(ids, ["secret"]) is None
        assert pc._active is None
    assert np.array_equal(r.packed_negative_mask(ids, ["secret"]), canon(r, ids, ["secret"]))


def test_sealed_and_evict_no_decode(stores, monkeypatch):
    r, w, ids, _e = stores
    assert r.packed_negative_mask(ids, ["secret"]) is not None
    clear_text_caches()
    assert pc._active is None
    assert r.packed_negative_mask(ids, ["secret"]) is not None
    w.set_meta("sealed", "1")
    w.commit()

    def bad(*a):
        pytest.fail("sealed input decoded")

    monkeypatch.setattr(pc, "decode", bad)
    assert r.packed_negative_mask(ids, ["secret"]) is None and pc._active is None
    assert r.packed_negative_mask(ids, ["secret"]) is None
    w.set_meta("sealed", "0")
    w.commit()
    monkeypatch.setattr(pc.vault, "current", lambda: object())
    assert r.packed_negative_mask(ids, ["secret"]) is None


def test_page_parity(stores, monkeypatch):
    r, _w, _ids, e = stores

    def run(q, offset, sort):
        page = search_page(r, e, q, limit=3, offset=offset, sort=sort, group=False)
        return page

    for q in [
        "-content:secret",
        "-content:public",
        "-content:secret -content:public",
        "type:text -content:secret",
    ]:
        for sort in ["name", "newest"]:
            for offset in [0, 2]:
                monkeypatch.setenv("AUTOFIND_RAM_FILTER", "0")
                a = run(q, offset, sort)
                monkeypatch.setenv("AUTOFIND_RAM_FILTER", "1")
                b = run(q, offset, sort)
                assert a == b, (q, offset, sort, a, b)


def test_real_vault_install_and_seal(stores, monkeypatch):
    r, w, ids, _e = stores
    assert r.packed_negative_mask(ids, ["secret"]) is not None
    vault = pc.vault
    key = vault.Vault(b"\x11" * 32)
    try:
        vault.install(key)
        assert pc._active is None
        w.seal_index()
        assert w.sealed
        assert r.packed_negative_mask(ids, ["secret"]) is None
        w.unseal_index()
        assert not w.sealed
        assert r.packed_negative_mask(ids, ["secret"]) is None  # still a loaded key
    finally:
        vault.install(None)
    assert np.array_equal(r.packed_negative_mask(ids, ["secret"]), canon(r, ids, ["secret"]))


def test_cross_profile_no_shared_cache(stores, tmp_path):
    r, _w, ids, e = stores
    assert r.packed_negative_mask(ids, ["secret"]) is not None
    w2 = Store(tmp_path / "other.db", e.name, e.dim)
    fid = w2.upsert_file(str(tmp_path / "other.txt"), 1, 1, "other", "text")
    w2.replace_chunks(fid, "public")
    w2.commit()
    r2 = Store(w2.path, e.name, e.dim, readonly=True)
    try:
        x = np.array([fid])
        assert r2.packed_negative_mask(x, ["secret"]) is None
        assert r2.packed_negative_mask(x, ["secret"]).tolist() == [True]
        assert r.packed_negative_mask(ids, ["secret"]) is None
        assert not r.packed_negative_mask(ids, ["secret"])[0]
    finally:
        r2.close()
        w2.close()


def test_no_bm25_lock_or_packed_wait(stores, monkeypatch):
    from threading import Event, Thread

    from core import store as storage

    r, _w, ids, _e = stores
    entered = Event()
    release = Event()
    orig = pc.decode

    def pause(row):
        entered.set()
        assert release.wait(5)
        return orig(row)

    monkeypatch.setattr(pc, "decode", pause)
    errors = []

    def build():
        try:
            assert r.packed_negative_mask(ids, ["secret"]) is not None
        except BaseException as e:
            errors.append(e)

    t = Thread(target=build)
    t.start()
    try:
        assert entered.wait(5)
        assert storage._BM25_LOCK.acquire(blocking=False)
        storage._BM25_LOCK.release()
        assert r.packed_negative_mask(ids, ["secret"]) is None
    finally:
        release.set()
        t.join(5)
    assert not errors and not t.is_alive()


def test_vault_transition_and_lookup_exclusive(stores, monkeypatch):
    from threading import Event, Thread

    r, _w, ids, _e = stores
    orig = pc.decode
    started = Event()
    release = Event()
    installed = Event()

    def pause(row):
        started.set()
        assert release.wait(5)
        return orig(row)

    monkeypatch.setattr(pc, "decode", pause)
    key = pc.vault.Vault(b"\x22" * 32)
    errors = []

    def build():
        try:
            r.packed_negative_mask(ids, ["secret"])
        except BaseException as ex:
            errors.append(ex)

    def install():
        try:
            pc.vault.install(key)
            installed.set()
        except BaseException as ex:
            errors.append(ex)

    a = Thread(target=build)
    b = Thread(target=install)
    a.start()
    try:
        assert started.wait(5)
        b.start()
        assert not installed.wait(0.05)
        assert r.packed_negative_mask(ids, ["secret"]) is None
        release.set()
        a.join(5)
        b.join(5)
        assert installed.is_set() and pc._active is None
        assert r.packed_negative_mask(ids, ["secret"]) is None
        assert not errors
    finally:
        release.set()
        a.join(5)
        if b.ident is not None:
            b.join(5)
        pc.vault.install(None)


def test_history_external_raw_content_edits(stores):
    import struct
    import zlib

    r, w, ids, _e = stores
    assert not r.packed_negative_mask(ids, ["secret"])[0]
    # History changes data_version; exact compressed fingerprint proves reuse.
    from core.store_personal import save_search_query

    save_search_query(w.conn, "history text")
    w.commit()
    assert not r.packed_negative_mask(ids, ["secret"])[0]
    # Direct SQL edit does not touch bm25_content_revision or content hash.
    old = w.get_meta("bm25_content_revision")
    data = zlib.compress(b"public")
    w.conn.execute(
        "UPDATE file_texts SET data=?,raw_len=?,offsets=? WHERE hash=(SELECT text_hash FROM files WHERE id=?)",
        (data, 6, struct.pack("=ii", 0, len(data)), int(ids[0])),
    )
    w.commit()
    assert w.get_meta("bm25_content_revision") == old
    assert r.packed_negative_mask(ids, ["secret"]) is None
    assert r.packed_negative_mask(ids, ["secret"])[0]


def test_concurrent_external_edit_during_revalidation(stores, monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")  # legacy exact digest path
    from core.store_personal import save_search_query

    r, w, ids, _e = stores
    assert not r.packed_negative_mask(ids, ["secret"])[0]
    save_search_query(w.conn, "history text")
    w.commit()
    orig = pc.hash_row
    calls = 0

    def raced(digest, row):
        nonlocal calls
        calls += 1
        if calls == 2:
            w.replace_chunks(int(ids[0]), "public")
            w.commit()
        return orig(digest, row)

    with monkeypatch.context() as m:
        m.setattr(pc, "hash_row", raced)
        assert r.packed_negative_mask(ids, ["secret"]) is None
        assert pc._active is None
    assert r.packed_negative_mask(ids, ["secret"])[0]
