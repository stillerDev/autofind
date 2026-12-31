"""Full scans use bounded local cached blocks without evicting hot snippets."""
from __future__ import annotations

import struct
import zlib
from collections import OrderedDict
from unittest import mock

import pytest

from core import store as storage
from core import vault
from core.store import Store, _iter_chunk_texts
from core.store_text_codec import pack_text


@pytest.fixture(autouse=True)
def reset_caches():
    prior = vault.current()
    storage.clear_text_caches()
    try:
        yield
    finally:
        vault.install(prior)
        storage.clear_text_caches()


def _seed(db, *, duplicate=False, count=300):
    with Store(db, ram_bm25=False) as store:
        d = store.conn.execute("INSERT INTO dirs(path) VALUES('C:/Synthetic/Chats')").lastrowid
        for i in range(count):
            if duplicate:
                text = "common invoice \u0421\u0447\u0435\u0442 " * 2200
            else:
                text = (f"file{i} " + ("rare_marker " if i == count-1 else "")
                        + "common invoice \u0421\u0447\u0435\u0442 " * 2200)
            packed = pack_text(text)
            sha = packed[0]
            store.conn.execute("INSERT OR IGNORE INTO file_texts VALUES(?,?,?,?,?)", packed)
            store.conn.execute(
                "INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at,text_hash) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (i+1, d, f"doc{i}.txt", len(text), i, sha, "text", 0, sha),
            )
            store.conn.execute("INSERT INTO chunks(id,file_id,ord,start,len) VALUES(?,?,?,?,?)",
                               (i+1, i+1, 0, 0, 1200))
        store.commit()


def test_broad_scan_preserves_hot_blocks_and_exact_results(tmp_path, monkeypatch):
    db = tmp_path / "synthetic.db"
    _seed(db)
    with Store(db, readonly=True, ram_bm25=False) as reader:
        summaries = []
        chunks = []
        regex = []
        retained = []
        for mode in ("0", "1"):
            storage.clear_text_caches()
            hot = reader.chunk_rows([1, 2, 3])
            initial = set(storage._BLOCK_CACHE)
            assert len(initial) == 3
            monkeypatch.setenv("AUTOFIND_SCAN_LOCAL_BLOCK_CACHE", mode)
            summaries.append([(fid, len(text), text[:80], text[-80:])
                              for fid, text in reader.iter_file_texts(range(1, 301))])
            retained.append((len(initial & set(storage._BLOCK_CACHE)), len(storage._BLOCK_CACHE)))
            assert reader.chunk_rows([1, 2, 3]) == hot
            chunks.append(list(_iter_chunk_texts(reader.conn)))
            regex.append(reader.regex_chunks("rare_marker", 10))
        assert summaries[0] == summaries[1]
        assert chunks[0] == chunks[1]
        assert regex[0] == regex[1] and len(regex[0]) == 1
        assert retained[0][0] == 0
        assert retained[1] == (3, 3)
        assert len(storage._BLOCK_CACHE) == 3  # chunk/regex scan only reused the hot cache


def test_scan_local_reuse_for_duplicates_and_small_selection_admits(tmp_path, monkeypatch):
    db = tmp_path / "duplicates.db"
    _seed(db, duplicate=True)
    monkeypatch.setenv("AUTOFIND_SCAN_LOCAL_BLOCK_CACHE", "1")
    with Store(db, readonly=True, ram_bm25=False) as reader:
        original = zlib.decompress
        with mock.patch.object(storage.zlib, "decompress", wraps=original) as spy:
            output = [(fid, len(text)) for fid, text in reader.iter_file_texts(range(1, 301))]
            assert len(output) == 300
            assert spy.call_count < 10  # reused identical nearby packed blocks
        assert not storage._BLOCK_CACHE
        assert len(list(reader.iter_file_texts([1]))) == 1
        assert storage._BLOCK_CACHE  # ordinary small explicit filter


def test_local_cache_bound_and_exact_authenticated_payload(monkeypatch):
    chunks = [zlib.compress(chr(65+i%26).encode() + str(i).encode()) for i in range(60)]
    offsets = [0]
    for chunk in chunks:
        offsets.append(offsets[-1]+len(chunk))
    data = b"".join(chunks)
    row = {"data": data, "block_size": 3, "offsets": struct.pack(f"={len(offsets)}i", *offsets)}
    baseline = storage._row_slice(row, 0, 180)
    storage.clear_text_caches()
    local = OrderedDict()
    assert storage._row_slice(row, 0, 180, admit_blocks=False, scan_cache=local) == baseline
    assert len(local) <= storage._SCAN_BLOCK_CACHE_ENTRIES
    assert not storage._BLOCK_CACHE

    key = vault.Vault(b"A"*32)
    sealed = dict(row, data=key.seal(data))
    vault.install(key)
    assert storage._row_slice(sealed, 0, 180, admit_blocks=False, scan_cache=local) == baseline
    vault.install(vault.Vault(b"B"*32))
    with pytest.raises(vault.VaultError):
        storage._row_slice(sealed, 0, 180, admit_blocks=False, scan_cache=local)
    vault.install(None)
    with pytest.raises(vault.VaultError):
        storage._row_slice(sealed, 0, 180, admit_blocks=False, scan_cache=local)
