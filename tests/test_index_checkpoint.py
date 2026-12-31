import sqlite3
from collections import namedtuple
from unittest.mock import patch

import pytest

from core.embed import HashingEmbedder
from core.index_checkpoint import indexing_checkpoint_policy
from core.store import Store


def pragma(store, name):
    return int(store.conn.execute("PRAGMA " + name).fetchone()[0])


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOFIND_FAST_INDEX", raising=False)
    monkeypatch.delenv("AUTOFIND_WAL_CHECKPOINT_PAGES", raising=False)
    e = HashingEmbedder()
    s = Store(tmp_path / "index.db", e.name, e.dim)
    yield s
    s.close()


def space(free):
    return namedtuple("Usage", "total used free")(2**40, 2**39, free)


def test_default_and_low_space_unchanged(store, monkeypatch):
    assert pragma(store, "wal_autocheckpoint") == 1000
    assert pragma(store, "synchronous") == 1
    with indexing_checkpoint_policy(store) as chosen:
        assert chosen is None and pragma(store, "wal_autocheckpoint") == 1000
    monkeypatch.setenv("AUTOFIND_WAL_CHECKPOINT_PAGES", "4096")
    with patch("core.index_checkpoint.shutil.disk_usage", return_value=space(2**20)):
        with indexing_checkpoint_policy(store) as chosen:
            assert chosen is None and pragma(store, "wal_autocheckpoint") == 1000


def test_opt_in_and_reset_after_exception(store, monkeypatch):
    monkeypatch.setenv("AUTOFIND_WAL_CHECKPOINT_PAGES", "4096")
    with patch("core.index_checkpoint.shutil.disk_usage", return_value=space(2**30)):
        with pytest.raises(RuntimeError, match="simulated"):
            with indexing_checkpoint_policy(store) as chosen:
                assert chosen == 4096 and pragma(store, "wal_autocheckpoint") == 4096
                assert pragma(store, "synchronous") == 1
                raise RuntimeError("simulated")
        assert pragma(store, "wal_autocheckpoint") == 1000
        with indexing_checkpoint_policy(store) as chosen:
            assert chosen == 4096
        assert pragma(store, "wal_autocheckpoint") == 1000


def test_readonly_and_custom_policy_and_fast_index(store, monkeypatch):
    monkeypatch.setenv("AUTOFIND_WAL_CHECKPOINT_PAGES", "4096")
    e = HashingEmbedder()
    r = Store(store.path, e.name, e.dim, readonly=True)
    try:
        with patch(
            "core.index_checkpoint.shutil.disk_usage", return_value=space(2**30)
        ):
            with indexing_checkpoint_policy(r) as chosen:
                assert chosen is None
            store.conn.execute("PRAGMA wal_autocheckpoint=1234")
            with indexing_checkpoint_policy(store) as chosen:
                assert chosen is None
            assert pragma(store, "wal_autocheckpoint") == 1234
            store.conn.execute("PRAGMA wal_autocheckpoint=1000")
            monkeypatch.setenv("AUTOFIND_FAST_INDEX", "1")
            with indexing_checkpoint_policy(store) as chosen:
                assert chosen is None
            assert pragma(store, "synchronous") == 1
    finally:
        r.close()


def test_larger_page_size_scales_policy(tmp_path, monkeypatch):
    p = tmp_path / "large-page.db"
    c = sqlite3.connect(p)
    c.execute("PRAGMA page_size=8192")
    c.execute("CREATE TABLE marker(id INTEGER)")
    c.commit()
    c.close()
    monkeypatch.delenv("AUTOFIND_FAST_INDEX", raising=False)
    monkeypatch.setenv("AUTOFIND_WAL_CHECKPOINT_PAGES", "4096")
    e = HashingEmbedder()
    s = Store(p, e.name, e.dim)
    try:
        assert pragma(s, "page_size") == 8192
        with patch(
            "core.index_checkpoint.shutil.disk_usage", return_value=space(2**30)
        ):
            with indexing_checkpoint_policy(s) as chosen:
                assert chosen == 2048 and pragma(s, "wal_autocheckpoint") == 2048
        assert pragma(s, "wal_autocheckpoint") == 1000
    finally:
        s.close()
