"""Startup diagnostics retain the same random, snapshot-consistent hash checks."""
from __future__ import annotations

import hashlib
import itertools
import sqlite3
import zlib
from collections import OrderedDict
from contextlib import closing

import pytest

from core import store as storage
from core import vault
from core.doctor import _verify_text_sample, self_test
from core.embed import HashingEmbedder
from core.store import Store
from core.store_text_codec import pack_text


def _seed(db, texts):
    embed = HashingEmbedder()
    with Store(db, embed.name, embed.dim, ram_bm25=False) as store:
        store.conn.executemany("INSERT INTO file_texts VALUES(?,?,?,?,?)", texts)
        store.commit()


def test_doctor_preserves_legacy_sealed_and_hot_cache(tmp_path, monkeypatch):
    db = tmp_path / "synthetic.db"
    legacy_text = "legacy document"
    legacy = (hashlib.sha256(legacy_text.encode()).digest(), len(legacy_text),
              0, b"", zlib.compress(legacy_text.encode()))
    modern = pack_text("Unicode synthetic sample \u03a9 \U0001f600 " * 1200)
    sealed = pack_text("Never try to decrypt this sample")
    sealed = (*sealed[:4], vault.Vault(b"k" * 32).seal(sealed[4]))
    _seed(db, [legacy, modern, sealed])

    # The diagnostic can reuse an existing decoded block, but must not add
    # freshly decompressed samples to a user's hot snippet cache.
    hot = OrderedDict([(b"hot block", "other query")])
    monkeypatch.setattr(storage, "_BLOCK_CACHE", hot)
    result = self_test(db, sample=3, model_dir=tmp_path / "models")
    assert result["ok"] and result["checks"]["hashes_verified"] == 2
    assert hot == {b"hot block": "other query"}
    result = self_test(db, sample=0, model_dir=tmp_path / "models")
    assert result["ok"] and result["checks"]["hashes_verified"] == 0


def test_random_selection_keeps_limit_without_replacement(tmp_path, monkeypatch):
    db = tmp_path / "synthetic.db"
    rows = [pack_text(f"unique document {i}") for i in range(8)]
    _seed(db, rows)
    original_slice = storage._row_slice
    visited = []

    def observe(row, *args, **kwargs):
        visited.append(row["hash"])
        return original_slice(row, *args, **kwargs)

    monkeypatch.setattr(storage, "_row_slice", observe)
    picked = []
    with Store(db, readonly=True, ram_bm25=False) as reader:
        # Force two opposite ranking sequences through SQLite's random() seam.
        # The sample must actually depend on random scores, and verify only
        # the chosen two rows (not a deterministic prefix or all eight).
        for direction in (1, -1):
            counter = itertools.count()
            reader.conn.create_function("random", 0, lambda d=direction, c=counter: d * next(c))
            visited.clear()
            problems = []
            assert _verify_text_sample(reader.conn, 2, problems) == 2
            assert not problems and not reader.conn.in_transaction
            assert len(set(visited)) == 2
            picked.append(set(visited))
        assert picked[0].isdisjoint(picked[1])
        assert (picked[0] | picked[1]) <= {r[0] for r in rows}


def test_doctor_keeps_a_snapshot_across_concurrent_blob_replacement(tmp_path, monkeypatch):
    db = tmp_path / "synthetic.db"
    _seed(db, [pack_text(f"valid plaintext {i}") for i in range(4)])
    original_slice = storage._row_slice
    replaced = False

    def replace_in_another_connection(row, *args, **kwargs):
        nonlocal replaced
        if not replaced:
            # The first sampled row has already been fetched. Corrupt the
            # others in a separate committed writer before they are fetched.
            # The check sees its earlier WAL snapshot, not mixed generations.
            with closing(sqlite3.connect(db, timeout=1)) as writer:
                writer.execute("UPDATE file_texts SET data=?", (b"broken",))
                writer.commit()
            replaced = True
        return original_slice(row, *args, **kwargs)

    monkeypatch.setattr(storage, "_row_slice", replace_in_another_connection)
    result = self_test(db, sample=4, model_dir=tmp_path / "models")
    assert replaced and result["ok"] and result["checks"]["hashes_verified"] == 4
    result = self_test(db, sample=4, model_dir=tmp_path / "models")
    assert not result["ok"]
    assert any("cannot be inflated" in p for p in result["problems"])


def test_read_snapshot_released_on_verify_error(tmp_path, monkeypatch):
    db = tmp_path / "synthetic.db"
    _seed(db, [pack_text("valid sample")])

    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic verifier failure")

    monkeypatch.setattr(storage, "_row_slice", fail)
    with Store(db, readonly=True, ram_bm25=False) as reader:
        with pytest.raises(RuntimeError, match="synthetic verifier failure"):
            _verify_text_sample(reader.conn, 1, [])
        assert not reader.conn.in_transaction
