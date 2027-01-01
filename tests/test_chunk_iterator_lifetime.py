"""Corpus iteration releases the previous joined document before a new read."""
import sqlite3
import weakref

import pytest

from core import store


@pytest.mark.parametrize("local_cache", ["0", "1"])
def test_chunk_iterator_releases_previous_text_before_next_digest(monkeypatch, local_cache):
    monkeypatch.setenv("AUTOFIND_SCAN_LOCAL_BLOCK_CACHE", local_cache)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE files(id INTEGER PRIMARY KEY, text_hash BLOB);
        CREATE TABLE chunks(id INTEGER PRIMARY KEY, file_id INTEGER, ord INTEGER, start INTEGER, len INTEGER);
        INSERT INTO files VALUES(1, x'01'), (2, x'01'), (3, x'02'), (4, NULL);
        INSERT INTO chunks VALUES(1, 1, 0, 0, 3), (2, 1, 1, 1, 2),
            (3, 2, 0, 2, 3), (4, 3, 0, 0, 3), (5, 4, 0, 0, 3);
    """)

    class TrackedText(str):
        pass

    previous = None
    calls = []

    def read_text(conn_arg, digest, *, admit_blocks, scan_cache):
        nonlocal previous
        assert conn_arg is conn
        if previous is not None:
            assert previous() is None, "old full document survives next decompression"
        assert admit_blocks == (local_cache == "0")
        assert (scan_cache is None) == admit_blocks
        calls.append(digest)
        text = TrackedText({b"\x01": "ab\u6c49\U0001f600z", b"\x02": "new text", None: ""}[digest])
        previous = weakref.ref(text)
        return text

    monkeypatch.setattr(store, "_read_text", read_text)
    try:
        assert list(store._iter_chunk_texts(conn)) == [
            (1, "ab\u6c49"), (2, "b\u6c49"), (3, "\u6c49\U0001f600z"), (4, "new"), (5, ""),
        ]
        assert calls == [b"\x01", b"\x02", None]
        assert previous() is None
    finally:
        conn.close()
