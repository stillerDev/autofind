"""Full reindex root reconstruction avoids retaining one row per indexed file."""
from __future__ import annotations

import random
import sqlite3
from pathlib import Path
from unittest import mock

import pytest

from core.config import IndexConfig
from core.indexing_service import _reindex_parent, reindex_index
from core.store import Store


def test_bounded_parent_memo_matches_path_for_mixed_anchors_and_unicode():
    rng = random.Random(2027)
    prefixes = [
        "C:/Synthetic/", "c:\\\\Synthetic\\", "D:\\dir/./child/",
        "C:/", "E:\\..\\dir\\", "//server/share/", "\\\\server\\",
        "\\\\?\\UNC\\server\\share\\", "\\\\?\\C:\\folder\\", "C:relative\\",
        "/usr/local/", "//root/", "relative/", "", "D:/dir/../",
    ]
    leaves = ["name.txt", ".", "..", "", "\u0421\u0447\u0435\u0442.txt", "\u6c49\u5b57", "D:", "foo:bar", "a ", "fi.le"]
    paths = [prefix + leaf for prefix in prefixes for leaf in leaves]
    paths += [prefix + f"file{rng.randrange(100)}.txt" for prefix in prefixes for _ in range(300)]
    # More distinct directories than the memo budget.
    absolute = str(Path.cwd().anchor)
    paths += [absolute + f"synthetic{i:05}/entry.txt" for i in range(5000)]
    rng.shuffle(paths)
    memo = {}
    for path in paths:
        assert _reindex_parent(path, memo) == str(Path(path).parent)
    assert len(memo) <= 4096


def test_real_store_same_roots_order_and_store_closed_before_job(tmp_path, monkeypatch):
    db = tmp_path / "synthetic.db"
    config = IndexConfig(home=tmp_path / "home")
    parent = str(tmp_path / "parent")
    dirs = [parent, str(Path(parent) / "nested"), str(tmp_path / "\u0421\u0447\u0435\u0442"), str(tmp_path / "\u6c49\u5b57")]
    with Store(db, ram_bm25=False) as store:
        store.conn.executemany("INSERT INTO dirs(path) VALUES(?)", [(d,) for d in dirs])
        # Include non-canonical legacy names, so Path.parent semantics matter.
        store.conn.executemany(
            "INSERT INTO file_rows(dir_id,name,size,mtime,sha256,kind,indexed_at) VALUES(?,?,?,?,?,?,?)",
            [(i+1, leaf, 10, 0, b"", "text", 0)
             for i in range(len(dirs)) for leaf in ("one.txt", "two.txt", "sub/legacy.txt", ".")],
        )
        store.commit()

    opened = []

    def open_store():
        store = Store(db, readonly=True, ram_bm25=False)
        opened.append(store)
        return store

    class Job:
        def start(self, roots, cfg, db_path, prune):
            assert cfg is config
            assert db_path == db
            assert prune is False
            with pytest.raises(sqlite3.ProgrammingError):
                opened[-1].conn.execute("SELECT 1")
            return True

    monkeypatch.setenv("AUTOFIND_STREAM_REINDEX_ROOTS", "0")
    expected = reindex_index(open_store, config, db, Job())
    monkeypatch.setenv("AUTOFIND_STREAM_REINDEX_ROOTS", "1")
    assert reindex_index(open_store, config, db, Job()) == expected
    assert expected["started"] and expected["roots"]


def test_empty_index_and_streamed_error_close_store(tmp_path, monkeypatch):
    db = tmp_path / "empty.db"
    config = IndexConfig(home=tmp_path / "home")
    with Store(db, ram_bm25=False):
        pass
    monkeypatch.setenv("AUTOFIND_STREAM_REINDEX_ROOTS", "1")
    store = Store(db, readonly=True, ram_bm25=False)
    job = mock.Mock()
    assert reindex_index(lambda: store, config, db, job) == {"error": "index is empty", "status": 409}
    job.start.assert_not_called()
    with pytest.raises(sqlite3.ProgrammingError):
        store.conn.execute("SELECT 1")

    with Store(db, ram_bm25=False) as writer:
        writer.record_name_only(str(tmp_path / "file.txt"), 10, 0, b"", "text")
        writer.commit()
    failing = Store(db, readonly=True, ram_bm25=False)
    with mock.patch("core.indexing_service._reindex_parent", side_effect=ValueError("synthetic path")):
        with pytest.raises(ValueError):
            reindex_index(lambda: failing, config, db, job)
    with pytest.raises(sqlite3.ProgrammingError):
        failing.conn.execute("SELECT 1")
    job.start.assert_not_called()
