"""Streaming a large digest group retains the exact stale-source selection."""
from __future__ import annotations

import hashlib
import sqlite3

import pytest

from core.store import Store


def _seed(store, tmp_path):
    digest = hashlib.sha256(b"same bytes").digest()
    existing = tmp_path / "existing.png"
    missing = tmp_path / "missing.png"
    later = tmp_path / "later.png"
    target = tmp_path / "target.png"
    existing.write_bytes(b"same bytes")
    target.write_bytes(b"same bytes")
    ids = [store.record_name_only(str(p), 10, i, digest, "image")
           for i, p in enumerate((existing, missing, later), 1)]
    store.set_pin(ids[1], True)
    store.set_note(ids[1], "synthetic note")
    store.set_tag(ids[1], "synthetic")
    store.conn.execute(
        "INSERT INTO images(path,file_id,sha256,width,height,size,mtime,phash) VALUES(?,?,?,?,?,?,?,?)",
        (str(missing), ids[1], digest, 1, 1, 10, 1, 4),
    )
    store.commit()
    return digest, existing, missing, later, target, ids


def test_streaming_same_source_and_personal_image_metadata(tmp_path, monkeypatch):
    with Store(tmp_path / "synthetic.db", ram_bm25=False) as store:
        digest, existing, missing, later, target, ids = _seed(store, tmp_path)
        actual = []
        for mode in ("0", "1"):
            monkeypatch.setenv("AUTOFIND_STREAM_RELOCATION_ROWS", mode)
            moved = store.relocate_stale(digest, str(target))
            assert moved == ids[1]
            assert store.get_file(str(existing))["id"] == ids[0]
            assert store.get_file(str(later))["id"] == ids[2]
            assert store.get_file(str(missing)) is None
            assert store.get_file(str(target))["id"] == ids[1]
            assert store.conn.execute("SELECT path FROM images WHERE file_id=?", (moved,)).fetchone()[0] == str(target)
            actual.append((store.pinned_ids(), store.notes_for([moved]), store.tags_for([moved])))
            store.rollback()
        assert actual[0] == actual[1] == ({ids[1]}, {ids[1]: "synthetic note"}, {ids[1]: ["synthetic"]})
        # The target already has its own ID: do not steal the missing row.
        own = store.record_name_only(str(target), 10, 3, digest, "image")
        store.commit()
        assert store.relocate_stale(digest, str(target)) is None
        assert store.get_file(str(target))["id"] == own
        assert store.get_file(str(missing))["id"] == ids[1]


def test_streamed_cursor_drains_and_closes_before_writes(tmp_path, monkeypatch):
    with Store(tmp_path / "synthetic.db", ram_bm25=False) as store:
        digest, _, _, _, target, ids = _seed(store, tmp_path)
        real = store.conn
        observed = {"rows": 0, "closed": False}

        class Cursor:
            def __init__(self, cursor):
                self.cursor = cursor

            def __iter__(self):
                for row in self.cursor:
                    observed["rows"] += 1
                    yield row

            def close(self):
                observed["closed"] = True
                self.cursor.close()

        class Connection:
            def __getattr__(self, name):
                return getattr(real, name)

            def execute(self, sql, *args):
                if sql == "SELECT id, path FROM files WHERE sha256 = ? AND length(sha256) > 0":
                    return Cursor(real.execute(sql, *args))
                if sql.startswith("UPDATE file_rows"):
                    assert observed == {"rows": 3, "closed": True}
                return real.execute(sql, *args)

        monkeypatch.setenv("AUTOFIND_STREAM_RELOCATION_ROWS", "1")
        monkeypatch.setattr(store, "conn", Connection())
        assert store.relocate_stale(digest, str(target)) == ids[1]
        assert observed == {"rows": 3, "closed": True}
        store.rollback()


def test_late_metadata_read_failure_does_not_move_selected_row(tmp_path, monkeypatch):
    with Store(tmp_path / "synthetic.db", ram_bm25=False) as store:
        digest, _, missing, _, target, ids = _seed(store, tmp_path)
        real = store.conn
        observed = {"closed": False}

        class BadCursor:
            def __init__(self, cursor):
                self.cursor = cursor

            def __iter__(self):
                yield next(self.cursor)
                yield next(self.cursor)  # selected missing source
                raise sqlite3.DatabaseError("synthetic late read failure")

            def close(self):
                observed["closed"] = True
                self.cursor.close()

        class Connection:
            def __getattr__(self, name):
                return getattr(real, name)

            def execute(self, sql, *args):
                if sql == "SELECT id, path FROM files WHERE sha256 = ? AND length(sha256) > 0":
                    return BadCursor(real.execute(sql, *args))
                assert not sql.startswith("UPDATE file_rows")
                return real.execute(sql, *args)

        monkeypatch.setenv("AUTOFIND_STREAM_RELOCATION_ROWS", "1")
        monkeypatch.setattr(store, "conn", Connection())
        with pytest.raises(sqlite3.DatabaseError, match="late read failure"):
            store.relocate_stale(digest, str(target))
        assert observed["closed"]
        store.rollback()
        assert store.get_file(str(missing))["id"] == ids[1]
        assert store.get_file(str(target)) is None
