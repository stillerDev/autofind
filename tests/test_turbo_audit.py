import struct
import zlib

import pytest

from core import store, vault


@pytest.fixture(autouse=True)
def reset_vault():
    prior = vault.current()
    try:
        yield
    finally:
        vault.install(prior)

def row_for(text, key=None, digest='same-audit-hash'):
    packed = zlib.compress(text)
    data = key.seal(packed) if key else packed
    return {'hash': digest, 'data':data, 'block_size':16,
            'offsets':struct.pack('=ii',0,len(packed))}

def test_warm_sealed_text_wrong_key_rejected():
    a,b = vault.Vault(b'A'*32),vault.Vault(b'B'*32)
    row = row_for(b'secret',a, digest='wrong-key')
    vault.install(a)
    assert store._row_slice(row,0,6)=='secret'
    vault.install(b)
    with pytest.raises(vault.VaultError):
        store._row_slice(row,0,6)

def test_warm_sealed_text_corrupt_ciphertext_rejected():
    a = vault.Vault(b'A'*32)
    row = row_for(b'secret',a, digest='corrupt')
    vault.install(a)
    assert store._row_slice(row,0,6)=='secret'
    row['data'] = row['data'][:-1]+bytes([row['data'][-1]^1])
    with pytest.raises(vault.VaultError):
        store._row_slice(row,0,6)

def test_block_cache_not_keyed_by_untrusted_row_hash():
    assert store._row_slice(row_for(b'alpha'),0,5)=='alpha'
    assert store._row_slice(row_for(b'bravo'),0,5)=='bravo'


def test_sealed_ranker_retired_on_key_change(tmp_path):
    from core.config import IndexConfig
    from core.embed import HashingEmbedder
    from core.indexer import run_index
    root = tmp_path / 'corpus'
    root.mkdir()
    (root / 'a.txt').write_text('classified kiwi mango secret '*20)
    emb = HashingEmbedder()
    with_store = store.Store(tmp_path / 'index.db', emb.name, emb.dim)
    try:
        run_index([root], IndexConfig(home=tmp_path / 'home'), with_store, emb)
        vault.install(vault.Vault(b'A'*32))
        with_store.seal_index()
        ranker = with_store.inram_bm25()
        assert ranker is not None
        vault.install(vault.Vault(b'B'*32))
        assert store._BM25['index'] is None
        try:
            assert with_store.inram_bm25(wait=0) is not ranker
        except vault.VaultError:
            pass
        vault.install(None)
        assert store._BM25['index'] is None
    finally:
        store.clear_bm25_cache()
        with_store.close()


def test_ocr_text_magic_prefix_is_not_ciphertext(tmp_path):
    from core.embed import HashingEmbedder
    emb = HashingEmbedder()
    db = store.Store(tmp_path / 'index.db', emb.name, emb.dim)
    secret = 'AFS1 plaintext sensitive OCR text starts with magic'
    try:
        db.conn.execute('INSERT INTO images(path,ocr_text) VALUES (?,?)', ('synthetic.png', secret))
        db.commit()
        v = vault.Vault(b'A'*32)
        vault.install(v)
        db.seal_index()
        assert db.sealed
        raw = db.conn.execute('SELECT ocr_text FROM images').fetchone()[0]
        assert isinstance(raw, bytes)
        assert secret.encode() not in raw
        assert v.open_bytes(raw).decode() == secret
        db.unseal_index()
        assert db.conn.execute('SELECT ocr_text FROM images').fetchone()[0] == secret
    finally:
        store.clear_bm25_cache()
        db.close()
