import struct
import zlib

import pytest

from core import image_service, vault
from core.config import IndexConfig
from core.store import Store, _pack_text, _row_text, _row_text_head


def _row(text):
    digest, length, block_size, offsets, data = _pack_text(text)
    return {"hash": digest, "raw_len": length, "block_size": block_size, "offsets": offsets, "data": data}


def test_text_head_matches_complete_decode_with_mixed_widths_and_wrong_block_lengths():
    mixed = "a" * 16384 + "汉字" * 8192 + "😀" * 16384 + "tail"
    row = _row(mixed)
    for limit in (0, 1, 25, 16383, 16384, 16385, 32769, 99999, -3):
        expected = _row_text(row)
        assert _row_text_head(row, limit) == (expected[:limit], len(expected))
    # The legacy reader truncates/slices each piece using declared block
    # coordinates, not concatenated length. Head must count the actual slices.
    raw_blocks = ["short", "x" * 20000, "尾😀"]
    blocks = [zlib.compress(x.encode()) for x in raw_blocks]
    offsets = [0]
    for block in blocks:
        offsets.append(offsets[-1] + len(block))
    bad_lengths = {"hash": b"x", "raw_len": 40000, "block_size": 16384,
                   "offsets": struct.pack("=4i", *offsets), "data": b"".join(blocks)}
    expected = _row_text(bad_lengths)
    for limit in (1, 40, 100000):
        assert _row_text_head(bad_lengths, limit) == (expected[:limit], len(expected))


def test_head_validates_corrupt_suffix_and_legacy_single_stream():
    row = _row("first " * 10000 + "last" * 10000)
    assert _row_text_head(row, 10)[0] == _row_text(row)[:10]
    damaged = dict(row, data=row["data"][:-1] + bytes([row["data"][-1] ^ 10]))
    assert _row_text(damaged) == ""
    assert _row_text_head(damaged, 10) == ("", 0)
    legacy = {"hash": b"j", "raw_len": 100, "block_size": 0, "offsets": b"", "data": zlib.compress("old😀text".encode())}
    assert _row_text_head(legacy, 4) == ("old😀", len("old😀text"))
    single = _row("single text")
    assert _row_text_head(single, 3) == ("sin", len("single text"))


def test_sealed_head_authenticates_all_data_even_after_valid_warm_read(monkeypatch):
    row = _row("secret header " * 6000)
    key = vault.Vault(b"t" * 32)
    sealed = dict(row, data=key.seal(row["data"]))
    monkeypatch.setattr(vault, "current", lambda: key)
    expected = _row_text(sealed)
    assert _row_text_head(sealed, 20) == (expected[:20], len(expected))
    monkeypatch.setattr(vault, "current", lambda: None)
    with pytest.raises(vault.VaultError):
        _row_text_head(sealed, 20)
    monkeypatch.setattr(vault, "current", lambda: vault.Vault(b"u" * 32))
    with pytest.raises(vault.VaultError):
        _row_text_head(sealed, 20)


def test_file_preview_full_payload_and_corruption_parity(tmp_path, monkeypatch):
    config = IndexConfig(home=tmp_path / "home", privacy=False)
    config.home.mkdir()
    text = "Header text and project summary. " * 5000 + "漢字😀 tail"
    row = _row(text)
    broken = _row("corrupt prefix " * 5000 + "tail")
    broken["data"] = broken["data"][:-1] + bytes([broken["data"][-1] ^ 1])
    with Store(config.db_path, ram_bm25=False) as store:
        store.conn.execute("INSERT INTO dirs(path) VALUES(?)", (str(tmp_path),))
        ids = []
        for i, record in enumerate((row, broken)):
            store.conn.execute("INSERT INTO file_texts(hash,raw_len,block_size,offsets,data) VALUES(?,?,?,?,?)", tuple(record[k] for k in ("hash", "raw_len", "block_size", "offsets", "data")))
            store.conn.execute("INSERT INTO file_rows(dir_id,name,size,mtime,sha256,kind,indexed_at,text_hash) VALUES(?,?,?,?,?,?,?,?)", (1, f"doc-{i}.docx", 100, 0, b"", "docx", 0, record["hash"]))
            ids.append(i+1)
    def reader():
        return Store(config.db_path, readonly=True, ram_bm25=False)
    for file_id in ids:
        for query in ("", "summary", "missing"):
            monkeypatch.setenv("AUTOFIND_BOUNDED_HOVER_TEXT", "0")
            expected = image_service.file_preview(reader, file_id, 1600, query, str, config)
            monkeypatch.setenv("AUTOFIND_BOUNDED_HOVER_TEXT", "1")
            assert image_service.file_preview(reader, file_id, 1600, query, str, config) == expected
