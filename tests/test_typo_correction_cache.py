"""Typo corrections may reuse only a verified committed vocabulary."""
import sqlite3
from unittest.mock import patch

import pytest

from core import store as storage
from core import vault
from core.embed import HashingEmbedder
from core.store import Store


@pytest.fixture
def stores(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        words = ["in" + chr(97 + i // 26) + chr(97 + i % 26) + "xyz" for i in range(180)]
        fid = w.upsert_file(str(tmp_path / "vocab.txt"), 100, 1, "vocab", "text")
        w.replace_chunks(fid, "invoice " + " ".join(words))
        w.commit()
        with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
            yield r, w, tmp_path


def test_repeated_correction_uses_cache_and_external_edit_invalidates(stores):
    r, w, tmp_path = stores
    expected, scanned = r._scan_correction("invocie")
    assert expected == "invoice" and scanned >= 128
    assert r._correct_term("invocie") == expected
    assert r._typo_corrections["invocie"] == expected
    with patch.object(r, "_scan_correction", side_effect=AssertionError("cache missed")):
        assert r._correct_term("invocie") == expected

    fid = w.upsert_file(str(tmp_path / "new.txt"), 100, 2, "new", "text")
    w.replace_chunks(fid, "invocie")
    w.commit()
    assert r._correct_term("invocie") is None
    assert "invocie" in r._typo_corrections
    assert r._typo_corrections["invocie"] is None
    w.drop_file(fid)
    w.commit()
    assert r._correct_term("invocie") == expected


def test_commit_during_scoring_does_not_publish_stale_correction(stores):
    r, w, tmp_path = stores
    original = r._scan_correction

    def raced(term):
        ans = original(term)
        fid = w.upsert_file(str(tmp_path / "raced.txt"), 100, 2, "race", "text")
        w.replace_chunks(fid, "invocie")
        w.commit()
        return ans

    with patch.object(r, "_scan_correction", raced):
        assert r._correct_term("invocie") == "invoice"
    assert "invocie" not in r._typo_corrections
    assert r._correct_term("invocie") is None


def test_cache_fail_closed_on_seal_transaction_identity_and_vault(stores):
    r, w, _tmp_path = stores
    assert r._correct_term("invocie") == "invoice"
    assert r._typo_corrections
    r.conn.execute("BEGIN")
    try:
        assert r._correct_term("invocie") == "invoice"
        assert not r._typo_corrections
    finally:
        r.conn.rollback()
    assert r._correct_term("invocie") == "invoice"
    with patch.object(storage.packed_content, "identity", return_value=("new", 1, 2)):
        assert r._correct_term("invocie") == "invoice"
        assert not r._typo_corrections
    assert r._correct_term("invocie") == "invoice"
    w.set_meta("sealed", "1")
    w.commit()
    assert r.bm25_typo("invocie", 10) == []
    assert not r._typo_corrections
    w.set_meta("sealed", "0")
    w.commit()
    assert r._correct_term("invocie") == "invoice"
    vault.install(vault.Vault(b"v" * 32))
    try:
        assert r._correct_term("invocie") == "invoice"
        assert not r._typo_corrections
    finally:
        vault.install(None)


def test_sql_error_or_uncertain_version_never_cached(stores):
    r, _w, _tmp_path = stores
    with patch.object(r, "_scan_correction", side_effect=sqlite3.OperationalError("temporary")):
        assert r._correct_term("invocie") is None
    assert "invocie" not in r._typo_corrections
    with patch.object(r, "_typo_data_version", return_value=None):
        assert r._correct_term("invocie") == "invoice"
        assert not r._typo_corrections
    assert r._correct_term("invocie") == "invoice"


def test_bounded_lru_and_short_scans_are_not_cached(stores, monkeypatch):
    r, _w, _tmp_path = stores
    monkeypatch.setattr(storage, "_TYPO_CACHE_TERMS", 4)
    with patch.object(r, "_scan_correction", side_effect=lambda term: (term, 200)):
        for i in range(10):
            assert r._correct_term(f"invocie{i}") == f"invocie{i}"
        assert len(r._typo_corrections) == 4
        assert list(r._typo_corrections) == [f"invocie{i}" for i in range(6, 10)]
        assert r._correct_term("invocie6") == "invocie6"
        assert r._correct_term("invocie10") == "invocie10"
        assert "invocie6" in r._typo_corrections and "invocie7" not in r._typo_corrections
    assert r._correct_term("zzzzzz") is None
    assert "zzzzzz" not in r._typo_corrections
    with patch.object(r, "_scan_correction", return_value=("long", 200)):
        assert r._correct_term("in" + "x" * 200) == "long"
        assert not r._typo_corrections
